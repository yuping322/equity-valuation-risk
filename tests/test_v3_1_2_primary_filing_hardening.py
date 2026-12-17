"""Regression tests for v3.1.2 primary-filing hardening guards across FQE, Bridge, Kill-Switch, and Portfolio Overlay."""

from __future__ import annotations

from equity_valuation_risk.deep_research.fqe import run_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.portfolio_overlay import (
    MACRO_OIL_GAS,
    construct_decorrelated_portfolio,
    infer_macro_buckets,
)


def _base_periods(latest_period: str = "2025-12-31", **overrides) -> list[dict]:
    p1 = {
        "period": "2023-12-31",
        "revenue": 1000.0,
        "net_income": 100.0,
        "operating_cash_flow": 120.0,
        "capex": 20.0,
        "cash": 500.0,
        "accounts_receivable": 100.0,
        "inventory": 80.0,
        "goodwill": 0.0,
        "total_debt": 100.0,
        "short_term_debt": 20.0,
        "equity": 800.0,
        "total_assets": 1200.0,
        "total_liabilities": 400.0,
    }
    p2 = {**p1, "period": "2024-12-31", "revenue": 1100.0, "net_income": 110.0, "operating_cash_flow": 130.0}
    p3 = {**p2, "period": latest_period, "revenue": 1200.0, "net_income": 120.0, "operating_cash_flow": 140.0}
    p3.update(overrides)
    return [p1, p2, p3]


def test_stale_financial_snapshot_caps_grade_and_triggers_watch(tmp_path):
    """Issue #1: Annual-only snapshot >210 days stale (e.g. Seres/COIN FY25 on 2026-12-17) cannot earn Grade A."""
    payload = {
        "company": "StaleCorp",
        "ticker": "STALE",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31"),
        "governance": {"audit_opinion": "unqualified"},
    }
    res = run_fqe(payload=payload, outdir=tmp_path)
    rule_ids = {rf["rule_id"] for rf in res["red_flags"]["red_flags"]}
    assert "fq_stale_001" in rule_ids
    assert res["verdict"]["scores"]["overall"] <= 0.79
    assert res["verdict"]["verdict"]["grade"] != "A"

    ks = aggregate_kill_switch(fqe_verdict={"verdict": res["verdict"], "red_flags": res["red_flags"]["red_flags"]})
    assert ks["action"] in {"WATCH", "REDUCE", "VETO"}


def test_sbc_to_fcf_over_50pct_triggers_high_flag_and_reduce(tmp_path):
    """Issue #3: SBC/FCF >= 50% (e.g. Coinbase 9M26 102.7%) triggers HIGH fq_sbc_001 and Kill-Switch REDUCE."""
    payload = {
        "company": "CryptoPlatform",
        "ticker": "COIN",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {
            "period": "2026-09-30",
            "revenue": 3848.6,
            "net_income": 100.0,
            "operating_cash_flow": 785.5,
            "capex": 85.0,
            "sbc_expense": 719.4,
            "cash": 8603.8,
            "total_debt": 6696.6,
            "short_term_debt": 748.8,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res = run_fqe(payload=payload, outdir=tmp_path)
    sbc_flags = [rf for rf in res["red_flags"]["red_flags"] if rf["rule_id"] == "fq_sbc_001"]
    assert sbc_flags and sbc_flags[0]["severity"] == "high"
    assert res["verdict"]["scores"]["overall"] <= 0.58

    ks = aggregate_kill_switch(fqe_verdict={"verdict": res["verdict"], "red_flags": res["red_flags"]["red_flags"]})
    assert ks["action"] == "REDUCE"


def test_core_operating_loss_masked_by_non_operating_gain_triggers_reduce(tmp_path):
    """Issue #4: Positive GAAP NI with negative operating/deducted profit (COIN Q3 / Seres Q3) triggers HIGH fq_qoe_001."""
    payload = {
        "company": "DisposalIllusion",
        "ticker": "09927",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {
            "period": "2026-09-30",
            "revenue": 85573.0,
            "net_income": 1420.0,
            "deducted_net_profit": -1365.0,
            "operating_cash_flow": -14511.0,
            "capex": 4152.0,
            "payables_vs_fy_pct": -39.0,
            "cash": 40536.0,
            "total_debt": 5143.0,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res = run_fqe(payload=payload, outdir=tmp_path)
    rule_ids = {rf["rule_id"] for rf in res["red_flags"]["red_flags"]}
    assert "fq_qoe_001" in rule_ids
    assert "fq_interim_004" in rule_ids
    assert res["verdict"]["scores"]["overall"] <= 0.48

    ks = aggregate_kill_switch(fqe_verdict={"verdict": res["verdict"], "red_flags": res["red_flags"]["red_flags"]})
    assert ks["action"] == "REDUCE"


def test_debt_maturity_wall_and_debt_funded_dividend_deficit(tmp_path):
    """Issue #5: Short-term debt wall (CM Port 72.8%) and debt-funded dividend deficit (Pfizer) are caught."""
    payload_pfe = {
        "company": "BigPharma",
        "ticker": "PFE",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {
            "period": "2026-09-30",
            "revenue": 46067.0,
            "net_income": 5681.0,
            "operating_cash_flow": 8825.0,
            "capex": 1542.0,
            "cash_dividend_paid": 7347.0,
            "cash": 14272.0,
            "total_debt": 62671.0,
            "short_term_debt": 10000.0,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res_pfe = run_fqe(payload=payload_pfe, outdir=tmp_path / 'pfe')
    div_flags = [rf for rf in res_pfe["red_flags"]["red_flags"] if rf["rule_id"] == "fq_div_001"]
    assert div_flags and div_flags[0]["severity"] == "high"
    assert aggregate_kill_switch(fqe_verdict={"verdict": res_pfe["verdict"], "red_flags": res_pfe["red_flags"]["red_flags"]})["action"] == "REDUCE"

    payload_port = {
        "company": "PortHoldings",
        "ticker": "00144",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {
            "period": "2026-06-30",
            "revenue": 7297.0,
            "net_income": 3832.0,
            "associate_profit": 2819.0,
            "operating_cash_flow": 4069.0,
            "capex": 691.0,
            "cash": 13354.0,
            "total_debt": 33518.0,
            "short_term_debt": 24411.0,
            "current_ratio": 0.72,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res_port = run_fqe(payload=payload_port, outdir=tmp_path / 'port')
    port_rules = {rf["rule_id"] for rf in res_port["red_flags"]["red_flags"]}
    assert "fq_debt_002" in port_rules
    assert "fq_qoe_001" in port_rules


def test_benign_wc_deleveraging_and_interim_peak_cycle_caught(tmp_path):
    """Issue #6: Yunnan Aluminium benign cash-rich WC change downgraded to low, while 9M annualized peak triggers fq_cycle_001."""
    payload = {
        "company": "YunnanAlu",
        "ticker": "000807",
        "as_of_date": "2026-12-17",
        "archetype": "INDUSTRIAL",
        "periods": _base_periods("2025-12-31", net_income=6055.0),
        "latest_interim_period": {
            "period": "2026-09-30",
            "revenue": 52616.0,
            "net_income": 11612.0,
            "operating_cash_flow": 14131.0,
            "capex": 281.0,
            "ar_vs_fy_pct": 364.3,
            "inv_vs_fy_pct": -16.6,
            "cash": 23178.0,
            "total_debt": 1999.0,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res = run_fqe(payload=payload, outdir=tmp_path)
    wc_flags = [rf for rf in res["red_flags"]["red_flags"] if rf["rule_id"] == "fq_interim_003"]
    assert wc_flags and wc_flags[0]["severity"] == "low"
    assert any(rf["rule_id"] == "fq_cycle_001" for rf in res["red_flags"]["red_flags"])


def test_financial_oci_divergence_and_industrial_score_cap(tmp_path):
    """Issue #2: Financial stocks without financial metrics cap at B (<=0.78); negative OCI (Sunshine) triggers REDUCE."""
    payload_no_fin = {
        "company": "GenericBank",
        "ticker": "03866",
        "as_of_date": "2026-12-17",
        "archetype": "FINANCIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {"period": "2026-09-30", "net_income": 46.2, "operating_cash_flow": 50.0},
        "governance": {"audit_opinion": "unqualified"},
    }
    res_no_fin = run_fqe(payload=payload_no_fin, outdir=tmp_path / 'bank')
    assert res_no_fin["verdict"]["scores"]["overall"] <= 0.78
    assert res_no_fin["verdict"]["verdict"]["grade"] != "A"

    payload_ins = {
        "company": "SunshineIns",
        "ticker": "06963",
        "as_of_date": "2026-12-17",
        "archetype": "FINANCIAL",
        "periods": _base_periods("2025-12-31"),
        "latest_interim_period": {
            "period": "2026-06-30",
            "net_income": 46.94,
            "comprehensive_income": -5.74,
            "comprehensive_solvency_ratio": 1.61,
            "operating_cash_flow": 50.0,
        },
        "governance": {"audit_opinion": "unqualified"},
    }
    res_ins = run_fqe(payload=payload_ins, outdir=tmp_path / 'ins')
    ins_rules = {rf["rule_id"] for rf in res_ins["red_flags"]["red_flags"]}
    assert "fq_fin_001" in ins_rules
    assert "fq_fin_002" in ins_rules
    assert res_ins["verdict"]["scores"]["overall"] <= 0.55
    assert aggregate_kill_switch(fqe_verdict={"verdict": res_ins["verdict"], "red_flags": res_ins["red_flags"]["red_flags"]})["action"] == "REDUCE"


def test_portfolio_overlay_ticker_fallback_prevents_oil_gas_leakage():
    """Issue #7: Generic 'INDUSTRIAL' US oil/gas tickers (EQT, TTE, E, COP) are properly bucketed into MACRO_OIL_GAS."""
    assert MACRO_OIL_GAS in infer_macro_buckets("INDUSTRIAL", "US", company_name="埃尼石油 (E)", ticker="E")
    assert MACRO_OIL_GAS in infer_macro_buckets("INDUSTRIAL", "US", company_name="道达尔 (TTE)", ticker="TTE")
    candidates = [
        {"ticker": tk, "name": tk, "market": "US", "industry": "INDUSTRIAL", "upside": 0.8, "fqe_score": 0.95, "fqe_grade": "A", "forensics_score": 0.0}
        for tk in ("EQT", "TTE", "E", "COP", "ADBE", "DHI", "06936", "00144")
    ]
    res = construct_decorrelated_portfolio(candidates, target_n=4, max_bucket_share=0.25)
    oil_cnt = sum(1 for item in res["selected"] if MACRO_OIL_GAS in (item.get("macro_buckets") or []))
    assert oil_cnt <= 1
