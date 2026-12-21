"""Regression tests for post-726c9d9 multi-round red-team & fuzz hardening."""

from __future__ import annotations

import json
import re
from pathlib import Path

from equity_valuation_risk.agent_bridge.mcp_tools import evr_export_fpe_restrictions
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.ic_portfolio_ranker import evaluate_case_for_ic
from equity_valuation_risk.deep_research.kill_switch import _extract_evr_gate
from equity_valuation_risk.deep_research.portfolio_overlay import (
    construct_decorrelated_portfolio,
)
from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.deep_research.quarterly_drift import (
    QuarterlyPoint,
    detect_quarterly_drift,
)
from equity_valuation_risk.deep_research.source_authority import classify_source_url
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown
from equity_valuation_risk.presentation.research_memo import render_research_memo
from equity_valuation_risk.providers.eastmoney_provider import _to_float as em_to_float
from equity_valuation_risk.providers.lixinger_provider import _to_float as lx_to_float
from equity_valuation_risk.research.event_store import (
    ResearchEventStore,
    check_data_readiness,
)
from equity_valuation_risk.valuation.core.engine import (
    Issues,
    calc_dcf,
    fmt_percent,
    safe_float,
)


def _assert_rfc8259(obj: object) -> None:
    json.dumps(obj, allow_nan=False, default=str)


def test_fqe_interim_sbc_and_dividend_do_not_mismatch_fy_against_q1_fcf() -> None:
    res = evaluate_fqe(
        {
            "company": "TechCo",
            "symbol": "TECH1",
            "as_of_date": "2025-05-15",
            "periods": [
                {
                    "period": "2023-12-31",
                    "revenue": 900.0,
                    "net_income": 180.0,
                    "operating_cash_flow": 220.0,
                    "capex": 40.0,
                    "equity": 900.0,
                    "total_assets": 1400.0,
                    "total_debt": 200.0,
                    "cash": 100.0,
                },
                {
                    "period": "2024-12-31",
                    "revenue": 1000.0,
                    "net_income": 200.0,
                    "operating_cash_flow": 250.0,
                    "capex": 50.0,
                    "equity": 1000.0,
                    "total_assets": 1500.0,
                    "sbc_expense": 30.0,  # 15% of FY FCF=200
                    "cash_dividend_paid": 100.0,  # 50% of FY FCF=200
                    "total_debt": 200.0,
                    "cash": 100.0,
                },
            ],
            "latest_interim_period": {
                "period": "2025-03-31",
                "revenue": 250.0,
                "net_income": 50.0,
                "operating_cash_flow": 60.0,
                "capex": 10.0,  # Q1 FCF=50; FY sbc/div must NOT be divided by Q1 FCF
                "total_debt": 200.0,
                "cash": 100.0,
            },
        }
    )
    rule_ids = {rf["rule_id"] for rf in res["verdict"]["red_flags"]}
    assert "fq_sbc_001" not in rule_ids
    assert "fq_div_001" not in rule_ids


def test_fqe_negative_capex_sign_matches_positive_capex_and_financial_interim_uses_fy_metrics() -> None:
    base_period = {
        "period": "2024-12-31",
        "revenue": 1000.0,
        "net_income": 100.0,
        "operating_cash_flow": 100.0,
        "equity": 1000.0,
        "total_assets": 1500.0,
        "total_debt": 100.0,
        "cash": 200.0,
    }
    res_neg = evaluate_fqe(
        {
            "symbol": "CAPEX1",
            "as_of_date": "2025-05-01",
            "periods": [{**base_period, "capex": -90.0}],
        }
    )
    res_pos = evaluate_fqe(
        {
            "symbol": "CAPEX1",
            "as_of_date": "2025-05-01",
            "periods": [{**base_period, "capex": 90.0}],
        }
    )
    assert res_neg["verdict"]["scores"] == res_pos["verdict"]["scores"]

    res_fin = evaluate_fqe(
        {
            "symbol": "600036",
            "archetype": "FINANCIAL",
            "as_of_date": "2025-05-01",
            "periods": [
                {
                    "period": "2024-12-31",
                    "revenue": 300.0,
                    "net_income": 140.0,
                    "operating_cash_flow": 160.0,
                    "capex": 5.0,
                    "equity": 1000.0,
                    "total_assets": 10000.0,
                    "cet1_ratio": 0.14,
                    "comprehensive_income": 145.0,
                }
            ],
            "latest_interim_period": {
                "period": "2025-03-31",
                "revenue": 80.0,
                "net_income": 38.0,
                "operating_cash_flow": 45.0,
                "capex": 1.0,
            },
        }
    )
    assert res_fin["verdict"]["scores"]["overall"] > 0.74


def test_fqe_adversarial_nan_inf_bool_and_strings_produce_rfc8259_json() -> None:
    res = evaluate_fqe(
        {
            "symbol": "600519",
            "as_of_date": "2026-12-17",
            "periods": [
                {
                    "period": "2023-12-31",
                    "revenue": float("nan"),
                    "net_income": True,
                    "operating_cash_flow": float("inf"),
                    "capex": -50.0,
                    "equity": 100.0,
                    "total_assets": float("nan"),
                    "total_debt": True,
                    "short_term_debt": False,
                    "cash": float("nan"),
                    "sbc_expense": float("inf"),
                    "asset_impairment_loss": "bad_str",
                    "diluted_shares": float("nan"),
                    "top5_customer_ratio": float("nan"),
                },
                {
                    "period": "2024-12-31",
                    "revenue": 100.0,
                    "net_income": 10.0,
                    "operating_cash_flow": 12.0,
                    "capex": -5.0,
                    "equity": 100.0,
                    "total_assets": 200.0,
                    "total_debt": 50.0,
                    "short_term_debt": 40.0,
                    "cash": 20.0,
                    "asset_impairment_loss": "not_a_number",
                    "diluted_shares": True,
                    "top5_customer_ratio": True,
                },
            ],
            "latest_interim_period": {
                "period": "2025-03-31",
                "net_income": 3.0,
                "operating_cash_flow": 4.0,
                "capex": 1.0,
                "asset_impairment_loss": "bad",
                "cash": "bad_cash",
                "restricted_cash": "bad_restr",
            },
        }
    )
    _assert_rfc8259(res)


def test_bridge_does_not_zero_fill_missing_interim_payables() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="600519.SH",
        symbol="600519",
        name="TestCo",
        market="A",
        periods=[
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-03-31",
                period_type="annual",
                known_at="2025-03-31",
                revenue=1000.0,
                net_profit_parent=200.0,
                ocf=250.0,
                capex=50.0,
                parent_equity=800.0,
                total_assets=1200.0,
                total_liabilities=400.0,
                accounts_payable=150.0,
                notes_payable=50.0,
            ),
            FinancialPeriod(
                report_period="2025-03-31",
                published_date="2025-04-30",
                period_type="Q1",
                known_at="2025-04-30",
                revenue=250.0,
                net_profit_parent=50.0,
                ocf=-10.0,
                capex=5.0,
                parent_equity=850.0,
                total_assets=1250.0,
                total_liabilities=400.0,
                accounts_payable=None,
                notes_payable=None,
            ),
        ],
    )
    facts = ledger_to_fqe_facts(ledger)
    lat_int = facts.get("latest_interim_period") or {}
    assert "payables_vs_fy_pct" not in lat_int


def test_ic_portfolio_ranker_edge_cases(tmp_path: Path) -> None:
    # 1. Missing valuation does not emit false valuation-aligned strength
    c_empty = evaluate_case_for_ic(tmp_path / "empty_case")
    assert not c_empty.strengths

    # 2. String "false" for valuation_aligned is parsed as False
    d_str = tmp_path / "str_false"
    d_str.mkdir()
    (d_str / "valuation_summary.json").write_text(
        json.dumps(
            {
                "market_outputs": {
                    "current_price": 100.0,
                    "target_price": 150.0,
                    "conservative_target_price": 130.0,
                    "upside": 0.50,
                    "conservative_upside": 0.30,
                    "valuation_aligned": "false",
                }
            }
        ),
        encoding="utf-8",
    )
    assert evaluate_case_for_ic(d_str).valuation_aligned is False

    # 3. STRONG BUY is recognized as bullish -> TIER_A_CORE_BUY
    d_sb = tmp_path / "strong_buy"
    (d_sb / "financial_quality").mkdir(parents=True)
    (d_sb / "valuation_summary.json").write_text(
        json.dumps(
            {
                "market_outputs": {
                    "current_price": 100.0,
                    "target_price": 150.0,
                    "conservative_target_price": 130.0,
                    "upside": 0.50,
                    "conservative_upside": 0.30,
                    "valuation_aligned": True,
                }
            }
        ),
        encoding="utf-8",
    )
    (d_sb / "financial_quality" / "verdict.json").write_text(
        json.dumps({"verdict": {"grade": "A"}, "scores": {"overall": 0.90}}),
        encoding="utf-8",
    )
    (d_sb / "subjective_thesis.json").write_text(
        json.dumps({"symbol": "TEST2", "ic_recommendation": "STRONG BUY"}),
        encoding="utf-8",
    )
    assert evaluate_case_for_ic(d_sb).decision_tier == "TIER_A_CORE_BUY"

    # 4. qa_verdict="Fail" without severity_counts blocks case to TIER_D_HOLD_AVOID
    (d_sb / "integrated").mkdir(parents=True)
    (d_sb / "integrated" / "qa_report.json").write_text(
        json.dumps({"qa_verdict": "Fail"}), encoding="utf-8"
    )
    assert evaluate_case_for_ic(d_sb).decision_tier == "TIER_D_HOLD_AVOID"


def test_source_authority_specific_cninfo_query_id_not_generic_portal() -> None:
    specific = classify_source_url(
        "https://www.cninfo.com.cn/new/disclosure/stock?stockCode=600519&announcementId=1219999999"
    )
    assert specific.is_generic_portal is False

    generic = classify_source_url(
        "https://www.cninfo.com.cn/new/disclosure/stock?stockCode=600519"
    )
    assert generic.is_generic_portal is True


def test_quarterly_drift_and_portfolio_overlay_and_mcp_rfc8259_nan_safety() -> None:
    qd = detect_quarterly_drift(
        quarters=[
            QuarterlyPoint(
                period_end="2024-03-31",
                revenue=100.0,
                gross_margin=float("nan"),
                net_income=10.0,
            ),
            QuarterlyPoint(
                period_end="2025-03-31",
                revenue=100.0,
                gross_margin=0.30,
                net_income=float("inf"),
            ),
        ],
        ytd_net_income_yoy=float("nan"),
        current_price=float("nan"),
        high_52w=100.0,
    )
    _assert_rfc8259(qd)

    po = construct_decorrelated_portfolio(
        [
            {
                "symbol": "600519",
                "industry": "白酒",
                "market": "CN",
                "upside": float("nan"),
                "fqe_score": 0.9,
                "returns": [0.01, float("nan"), 0.02],
            },
            {
                "symbol": "AAPL",
                "industry": "Tech",
                "market": "US",
                "upside": 0.3,
                "fqe_score": float("inf"),
                "returns": [0.01, 0.02, 0.03],
            },
        ]
    )
    _assert_rfc8259(po)

    mv = evr_export_fpe_restrictions(
        [
            {
                "instrument_id": "600519.SH",
                "augmented_gate": {"action": "REDUCE", "max_weight_cap": float("nan")},
            },
            {
                "instrument_id": "600519.SH",
                "augmented_gate": {"action": "PASS", "max_weight_cap": 0.05},
            },
        ]
    )
    _assert_rfc8259(mv)
    assert mv["restricted_instruments"][0]["max_weight_cap"] == 0.05


def test_qa_catches_integer_stale_target_and_avoid_rating_conflict(tmp_path: Path) -> None:
    (tmp_path / "subjective_thesis.json").write_text(
        json.dumps(
            {
                "symbol": "600519",
                "ic_recommendation": "AVOID",
                "core_thesis_summary": "我们给予BUY评级，目标价 150元。",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "valuation_summary.json").write_text(
        json.dumps(
            {"market_outputs": {"current_price": 100.0, "target_price": 100.0, "upside": 0.0}}
        ),
        encoding="utf-8",
    )
    qa_report = run_qa(tmp_path)
    descs = " ".join(str(i.get("description", "")) for i in qa_report.get("issues", []))
    assert "THESIS_PROSE_STALE_TARGET" in descs
    assert "THESIS_PROSE_RATING_CONFLICT" in descs


def test_kill_switch_and_providers_reject_bool() -> None:
    ks = _extract_evr_gate({"augmented_gate": {"action": "PASS", "max_weight_cap": True}}, cash_pool_whitelisted=False)
    assert ks["action"] == "PASS"
    assert em_to_float(True) is None
    assert em_to_float(False) is None
    assert lx_to_float(True) is None
    assert lx_to_float(False) is None


def test_event_store_non_calendar_periods_and_price_refresh_none_ledger(tmp_path: Path) -> None:
    ok_diff, _ = check_data_readiness(
        {"periods": [{"report_period": "2024-05-31", "known_at": "2024-07-01"}]},
        expected_period="2024-08-31",
        decision_at="2024-10-01",
    )
    assert ok_diff is False

    ok_inv, _ = check_data_readiness(
        {"periods": [{"report_period": "bad", "known_at": "2024-07-01"}]},
        expected_period="also_bad",
        decision_at="2024-10-01",
    )
    assert ok_inv is False

    store = ResearchEventStore(tmp_path)
    ek, _ = store.ingest_event(
        instrument_id="600519.SH",
        source="cninfo",
        announcement_id="ann_1",
        event_type="price_refresh",
        report_period="2024-12-31",
        published_at="2025-04-01",
        ingested_at="2025-04-01",
    )
    pr = store.process_event(ek, ledger=None, decision_at="2025-04-02", mode="price_refresh")
    assert pr.status == "failed"
    assert pr.reasons and "Structured ledger is required" in pr.reasons[0]


def test_valuation_engine_and_presentation_nan_safety() -> None:
    assert safe_float(float("nan"), 0.0) == 0.0
    assert safe_float(float("inf"), 1.5) == 1.5
    assert safe_float(True, 0.0) == 0.0
    assert fmt_percent(float("nan")) == "N/A"
    assert fmt_percent(float("inf")) == "N/A"

    dcf_out = calc_dcf(
        financials={
            "historical": [
                {"year": 2024, "revenue": 100.0, "ebit": 20.0, "da": 5.0, "capex": 5.0, "nwc": 10.0}
            ]
        },
        balance_sheet={"cash": 10.0, "debt": 20.0},
        assumptions={
            "projection_years": 5,
            "revenue_growth": [0.1, float("nan"), 0.08, 0.06, 0.05],
            "ebit_margin": [0.2, 0.2, 0.2, 0.2, 0.2],
            "tax_rate": 0.25,
            "wacc": 0.08,
            "terminal_growth": 0.09,
        },
        issues=Issues(),
    )
    _assert_rfc8259(dcf_out)

    md1 = render_verdict_markdown(
        {
            "instrument_id": "600519.SH",
            "symbol": "600519",
            "name": "TestCo",
            "as_of": "2026-12-17",
            "normalized_metrics": {"roic": float("nan"), "fcf_margin": float("inf"), "revenue": True},
            "valuation": {"wacc": float("nan"), "wacc_low": float("inf"), "wacc_high": float("-inf")},
            "expectations": {"implied_5y_fcf_cagr": float("nan")},
        }
    )
    assert re.search(r"\b(nan|inf)\b", md1.lower()) is None

    md2 = render_research_memo(
        evr_verdict={"symbol": "600519", "score": float("nan")},
        fq_verdict={"scores": {"overall": float("nan")}, "verdict": {"grade": "B"}},
        qa_report={"qa_verdict": "Pass", "severity_counts": {"Critical": 0}},
    )
    assert re.search(r"\b(nan|inf)\b", md2.lower()) is None


# ---------------------------------------------------------------------------
# Round 4 & 5: Full-tree float/clamp/IRR/analytics/CLI hardening regressions
# ---------------------------------------------------------------------------

def test_round4_all_float_helpers_reject_bool_nan_inf():
    import math
    from equity_valuation_risk.deep_research.qa import _safe_float as qa_sf
    from equity_valuation_risk.earnings.storage.lixinger_provider import _to_float as earn_lix_tf
    from equity_valuation_risk.forensics.adapters.financial_fetcher import _to_float as ff_tf
    from equity_valuation_risk.presentation.charts import _safe_float as ch_sf
    from equity_valuation_risk.valuation.adapters.akshare_adapter import _to_float as ak_tf
    from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import _to_float as emg_tf
    from equity_valuation_risk.valuation.models.build_comps import _safe_float as bc_sf

    for fn in (qa_sf, earn_lix_tf, ff_tf, ch_sf, ak_tf, emg_tf):
        assert fn(True) is None
        assert fn(False) is None
        assert fn(float("nan")) is None
        assert fn(float("inf")) is None
        assert fn(float("-inf")) is None
        assert fn(12.5) == 12.5

    assert bc_sf(True, -1.0) == -1.0
    assert bc_sf(float("nan"), -1.0) == -1.0
    assert bc_sf(float("inf"), -1.0) == -1.0
    assert bc_sf(12.5, -1.0) == 12.5


def test_round4_clamp_helpers_never_promote_nan_to_upper_bound():
    from equity_valuation_risk.forensics.engine.scoring import clamp as f_clamp
    from equity_valuation_risk.forensics.engine.combos import _clamp as c_clamp
    from equity_valuation_risk.deep_research.fqe import _clamp as fqe_clamp
    from equity_valuation_risk.deep_research.multi_track_funnel import _clamp as mtf_clamp

    for fn in (f_clamp, c_clamp, fqe_clamp, mtf_clamp):
        assert fn(float("nan"), 0.0, 100.0) == 0.0
        assert fn(float("-inf"), 0.0, 100.0) == 0.0
        assert fn(50.0, 0.0, 100.0) == 50.0


def test_round4_valuation_engine_and_analytics_nan_guards():
    import json
    from equity_valuation_risk.valuation.core import engine, analytics

    assert engine.safe_ratio(float("nan"), 10.0) is None
    assert engine.safe_ratio(10.0, float("inf")) is None
    assert engine.safe_ratio(True, 10.0) is None
    assert engine.safe_ratio(10.0, 2.0) == 5.0

    # NaN cash flow must return None rather than upper-bound 5.0 (500% IRR)
    assert engine.compute_irr([-100.0, float("nan"), 120.0]) is None
    assert engine.compute_irr([-100.0, 110.0]) is not None

    # NaN weight or value must be ignored rather than poisoning total
    assert engine.compute_weighted_value({"dcf": float("nan"), "ddm": 1.0}, {"dcf": 100.0, "ddm": 50.0}) == 50.0
    assert engine.compute_weighted_value({"dcf": 1.0}, {"dcf": float("nan")}) is None

    fin = {"revenue": 1000.0, "ebit": 150.0, "da": 50.0, "capex": 60.0, "nwc_change": 10.0}
    bs = {"cash": 200.0, "debt": 100.0, "minority_interest": 0.0, "preferred_equity": 0.0}
    assump = {"wacc": 0.10, "terminal_growth": 0.03, "tax_rate": 0.25, "years": 5, "revenue_growth": [0.1] * 5, "ebit_margin": [0.15] * 5}
    dcf_res = engine.calc_dcf(fin, bs, assump, engine.Issues())

    for bad_price in (float("nan"), float("inf"), 0.0, -5.0):
        rdcf = analytics.calc_reverse_dcf(fin, bs, assump, 100.0, bad_price, dcf_res, engine.calc_dcf, engine.Issues)
        assert rdcf["status"] == "SKIPPED"
        json.dumps(rdcf, allow_nan=False)

    for bad_shares in (float("nan"), float("inf"), 0.0, -10.0):
        sens = analytics.calc_sensitivity_matrices(fin, bs, assump, bad_shares, 15.0, dcf_res, engine.calc_dcf, engine.Issues)
        assert sens["status"] == "SKIPPED"
        json.dumps(sens, allow_nan=False)


def test_round4_forensics_cli_returns_int_zero(tmp_path):
    import json
    from equity_valuation_risk.forensics.cli import main as forensics_main

    inp = tmp_path / "sample.json"
    inp.write_text(
        json.dumps({
            "symbol": "000001.SZ",
            "name": "TestCo",
            "as_of_date": "2025-05-01",
            "report_period": "2024-12-31",
            "financials": {"revenue": 1000.0, "net_income": 100.0, "ocf": 110.0},
        }),
        encoding="utf-8",
    )
    rc = forensics_main(["--input", str(inp), "--output-dir", str(tmp_path / "out")])
    assert rc == 0 and isinstance(rc, int)


def test_round4_eastmoney_global_sum_present_ignores_nan_bool():
    from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import _sum_present

    assert _sum_present({"a": float("nan"), "b": True, "c": 10.5}, ("a", "b", "c")) == 10.5
    assert _sum_present({"a": float("nan"), "b": float("inf")}, ("a", "b")) is None


# ---------------------------------------------------------------------------
# Round 6: 0-value preservation, DCF negative-WACC complex crash, empty growth list
# ---------------------------------------------------------------------------

def test_round6_calc_dcf_negative_wacc_does_not_crash_with_complex():
    import json
    from equity_valuation_risk.valuation.core import engine

    fin = {"revenue": 1000.0, "ebit": 150.0, "da": 50.0, "capex": 60.0, "nwc_change": 10.0}
    bs = {"cash": 200.0, "debt": 100.0, "minority_interest": 0.0, "preferred_equity": 0.0}
    issues = engine.Issues()
    res = engine.calc_dcf(
        fin,
        bs,
        {"wacc": -1.5, "terminal_growth": -2.0, "tax_rate": 0.25, "years": 5, "revenue_growth": [0.1] * 5, "ebit_margin": [0.15] * 5},
        issues,
    )
    assert res["equity_value"] is None
    assert issues.errors
    json.dumps(res, allow_nan=False)


def test_round6_calc_financials_model_empty_growth_list_and_bad_ke():
    import json
    from equity_valuation_risk.valuation.core import engine

    issues = engine.Issues()
    res = engine.calc_financials_model(
        {"book_value": 1000.0, "roe": 0.12, "cost_of_equity": -1.0, "growth": []},
        issues,
    )
    assert res["value"] is not None
    json.dumps(res, allow_nan=False)


def test_round6_analytics_preserves_zero_growth_and_zero_terminal_growth():
    from equity_valuation_risk.valuation.core import engine, analytics

    fin = {"revenue": 1000.0, "ebit": 150.0, "da": 50.0, "capex": 60.0, "nwc_change": 10.0}
    bs = {"cash": 200.0, "debt": 100.0, "minority_interest": 0.0, "preferred_equity": 0.0}
    assump = {"wacc": 0.10, "terminal_growth": 0.0, "tax_rate": 0.25, "years": 5, "revenue_growth": 0.0, "ebit_margin": [0.15] * 5}
    dcf_res = engine.calc_dcf(fin, bs, assump, engine.Issues())
    rdcf = analytics.calc_reverse_dcf(fin, bs, assump, 100.0, 10.0, dcf_res, engine.calc_dcf, engine.Issues)
    assert rdcf.get("base_avg_revenue_growth") == 0.0
    sens = analytics.calc_sensitivity_matrices(fin, bs, assump, 100.0, 10.0, dcf_res, engine.calc_dcf, engine.Issues)
    assert sens["wacc_vs_terminal_growth"]["terminal_growth_axis"][2] == 0.0


def test_round6_gate_preserves_zero_corroborated_count():
    from equity_valuation_risk.core.gate.engine import evaluate_gate
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod

    p = FinancialPeriod(
        report_period="2024-12-31", published_date="2025-04-01", known_at="2025-04-01",
        revenue=1000.0, operating_profit=100.0, net_profit_parent=80.0, ocf=90.0,
    )
    ledger = CanonicalFinancialLedger(
        instrument_id="000001.SZ", symbol="000001.SZ", name="TestCo", market="A_SHARE",
        as_of="2025-05-01", periods=[p],
    )
    _quant_gate, aug_gate = evaluate_gate(
        ledger,
        qualitative_facts={
            "event_facts": [{
                "fact_type": "supply_chain_rumor",
                "source_tier": "tier1_financial_media",
                "summary": "Unconfirmed supply issue",
                "severity": "low",
                "corroborated_count": 0,
                "known_at": "2025-04-20",
            }],
        },
    )
    assert any("corroborated=0" in w for w in aug_gate.warnings)


# ---------------------------------------------------------------------------
# Round 7: Research memo NaN/Inf/bool rendering & snapshot prev_wacc guard
# ---------------------------------------------------------------------------

def test_round7_research_memo_rejects_nan_inf_bool_upside_and_target():
    import re
    from equity_valuation_risk.presentation.research_memo import render_research_memo

    md = render_research_memo(
        manifest={"symbol": "000001.SZ", "name": "TestCo", "as_of": "2025-05-01"},
        valuation_summary={
            "market_outputs": {
                "current_price": 10.0,
                "target_price": float("nan"),
                "upside": float("inf"),
                "currency": "CNY",
            }
        },
    )
    assert re.search(r"\b(nan|inf)\b", md.lower()) is None
    assert "+inf%" not in md.lower()


def test_round7_snapshot_ignores_bool_and_inf_prev_wacc():
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod, MarketDataSnapshot
    from equity_valuation_risk.research.snapshot import ResearchRequest, build_research_snapshot

    p = FinancialPeriod(
        report_period="2024-12-31", published_date="2025-04-01", known_at="2025-04-01",
        revenue=1000.0, operating_profit=150.0, net_profit_parent=120.0, ocf=130.0, capex=20.0,
    )
    ledger = CanonicalFinancialLedger(
        instrument_id="000001.SZ", symbol="000001.SZ", name="TestCo", market="A_SHARE",
        as_of="2025-05-01", periods=[p],
        market_data=MarketDataSnapshot(as_of="2025-05-01", price=10.0, shares_outstanding=100.0, market_cap=1000.0),
    )
    for bad_wacc in (True, float("inf"), float("nan")):
        snap = build_research_snapshot(
            request=ResearchRequest(instrument_id="000001.SZ", decision_at="2025-05-01", mode="price_refresh"),
            ledger=ledger,
            previous_snapshot={"snapshot_id": "prev_1", "verdict": {"expectations": {"wacc_used": bad_wacc}}},
        )
        wacc_used = (snap.verdict.get("expectations") or {}).get("wacc_used")
        assert wacc_used is None or (wacc_used < 0.50)
