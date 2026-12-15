#!/usr/bin/env python3
"""
Comprehensive test suite for upgraded valuation plugin (v2):
- Reverse DCF accuracy, round-trip consistency, and non-monotonic/inverted slope handling
- 2D Sensitivity Matrices (WACC x g, Growth x Margin)
- Historical Valuation Percentile Anchor & cross-check warning
- DataBuilder LTM calculation, industry routing, financials Residual Income + P/B model
- P0/P1/P2 boundary tests:
  * Flat scenario ordering (upside > base > downside) & legacy nested unwrap
  * WACC cost_of_capital contract end-to-end
  * Financials (bank/insurance/broker/internet-finance) routing & FCFF exclusion
  * Expansion-phase Capex steady-state terminal convergence
  * Negative terminal FCF / negative equity QC FAIL gate & target price floor at 0.0
  * Turnaround profitability breakout (avoiding 2% clamp from early loss years)
  * Cyclical downturn & shrinking-revenue high-NWC windfall guard
  * Restricted cash truly reducing equity value (no non-operating asset cancellation)
  * NONCURRENT_LIAB_1YEAR debt inclusion & missing comps/historical graceful degradation
- Football Field (with Industry Model bar & negative axis) & Sensitivity Heatmap PNG generation
- Case archiving, snapshot diffing, and Batch screening runner (upside_pct populated & sorted)
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

from equity_valuation_risk.common.paths import valuation_examples_dir

import pytest

from equity_valuation_risk.valuation.adapters.data_builder import _normalize_fs_row, build_valuation_input, compute_ltm_flow, infer_industry_routing
from equity_valuation_risk.valuation.core.analytics import (
    _bisect_solve,
    calc_historical_valuation_anchor,
    calc_reverse_dcf,
    calc_sensitivity_matrices,
)
from equity_valuation_risk.valuation.core.engine import (
    Issues,
    apply_assumption_engine,
    calc_dcf,
    calc_scenarios,
    load_input,
    normalize_inputs,
    run_valuation,
)
from equity_valuation_risk.valuation.reporting.batch_runner import load_batch_targets, run_batch
from equity_valuation_risk.valuation.reporting.charts import generate_football_field_chart, generate_sensitivity_heatmap
from equity_valuation_risk.valuation.reporting.snapshot import archive_case, diff_snapshots, list_snapshots

SAMPLE_INPUT = valuation_examples_dir() / "sample_input.json"


@pytest.fixture
def sample_data():
    data = load_input(SAMPLE_INPUT)
    data["historical_valuation"] = {
        "window_years": 5,
        "pe_ttm": {"current": 14.0, "percentile": 22.0, "p25": 15.0, "p50": 19.0, "p75": 24.0, "p90": 28.0},
        "pb": {"current": 2.1, "percentile": 18.0, "p25": 2.3, "p50": 3.0, "p75": 3.8, "p90": 4.5},
        "ev_ebitda": {"current": 8.5, "percentile": 25.0, "p25": 8.5, "p50": 11.0, "p75": 13.5, "p90": 16.0},
    }
    data.setdefault("balance_sheet", {})["book_value"] = 18000.0
    return data


def _prep(data):
    issues = Issues()
    norm = normalize_inputs(
        data.get("financials", {}),
        data.get("balance_sheet", {}),
        data.get("shares", {}),
        data.get("adjustments", {}),
        issues,
    )
    assump, _ = apply_assumption_engine(
        meta=data.get("meta", {}),
        financials=norm["financials"],
        balance_sheet=norm["balance_sheet"],
        shares=norm["shares"],
        market=data.get("market", {}),
        assumptions=data.get("assumptions", {}),
        issues=issues,
    )
    dcf = calc_dcf(norm["financials"], norm["balance_sheet"], assump, issues)
    return norm, assump, dcf


def test_reverse_dcf_round_trip(sample_data):
    norm, assump, dcf = _prep(sample_data)
    shares = norm["shares"]["diluted"]
    cp = sample_data["market"]["current_price"]
    rev = calc_reverse_dcf(norm["financials"], norm["balance_sheet"], assump, shares, cp, dcf, calc_dcf, Issues)

    assert rev["status"] == "OK"
    assert rev["implied_revenue_cagr_status"] == "SOLVED"
    assert rev["implied_wacc_status"] == "SOLVED"
    assert rev["implied_revenue_cagr"] < rev["base_avg_revenue_growth"]
    assert rev["growth_gap_vs_base"] < 0
    check_assump = copy.deepcopy(assump)
    years = check_assump["projection_years"]
    check_assump["revenue_growth"] = [rev["implied_revenue_cagr"]] * years
    check_assump["wacc"] = rev["base_wacc"]
    check_assump.pop("cost_of_capital", None)
    check_assump.pop("wacc_components", None)
    check_dcf = calc_dcf(norm["financials"], norm["balance_sheet"], check_assump, Issues())
    reconstructed_px = check_dcf["equity_value"] / shares
    assert abs(reconstructed_px - sample_data["market"]["current_price"]) / sample_data["market"]["current_price"] < 0.002


def test_sensitivity_matrices_center_matches_base(sample_data):
    norm, assump, dcf = _prep(sample_data)
    shares = norm["shares"]["diluted"]
    cp = sample_data["market"]["current_price"]
    base_px = round(dcf["equity_value"] / shares, 2)

    sens = calc_sensitivity_matrices(norm["financials"], norm["balance_sheet"], assump, shares, cp, dcf, calc_dcf, Issues)
    assert sens["status"] == "OK"
    wt = sens["wacc_vs_terminal_growth"]
    gm = sens["growth_vs_margin"]
    assert len(wt["prices"]) == 5 and len(wt["prices"][0]) == 5
    assert len(gm["prices"]) == 5 and len(gm["prices"][0]) == 5
    assert abs(wt["prices"][2][2] - base_px) < 0.05
    assert abs(gm["prices"][2][2] - base_px) < 0.05
    assert wt["prices"][4][2] < wt["prices"][0][2]


def test_historical_anchor_and_cross_check_warning(sample_data):
    norm, _, _ = _prep(sample_data)
    shares = norm["shares"]["diluted"]
    hist_ok = calc_historical_valuation_anchor(sample_data, norm["financials"], norm["balance_sheet"], shares, dcf_target_price=40.0)
    assert hist_ok["status"] == "OK"
    assert hist_ok["regime"] == "历史低估 (<P25)"
    assert hist_ok["cross_check_warning"] is None
    assert hist_ok["composite_price_range"]["low_p25"] < hist_ok["composite_price_range"]["high_p75"]

    hist_warn = calc_historical_valuation_anchor(sample_data, norm["financials"], norm["balance_sheet"], shares, dcf_target_price=200.0)
    assert hist_warn["cross_check_warning"] is not None


def test_compute_ltm_flow():
    rows = [
        {"date": "2024-09-30", "revenue": 700.0},
        {"date": "2024-12-31", "revenue": 1000.0},
        {"date": "2025-09-30", "revenue": 850.0},
    ]
    val, basis = compute_ltm_flow(rows, "revenue")
    assert val == pytest.approx(1150.0)
    assert "LTM" in basis

    val2, basis2 = compute_ltm_flow(rows[:2], "revenue")
    assert val2 == pytest.approx(1000.0)
    assert basis2 == "FY2024"


def test_industry_routing():
    for label in ("股份制银行", "非银行金融-保险", "非银行金融-证券", "互联网-互联网金融"):
        m_type, weights, notes = infer_industry_routing(label)
        assert m_type == "financials"
        assert weights["industry"] == pytest.approx(0.65)
        assert "dcf" not in weights
        assert notes

    m_type2, weights2, _ = infer_industry_routing("白酒")
    assert m_type2 is None
    assert weights2 == {"dcf": 0.6, "comps": 0.4}


def test_data_builder_end_to_end_pipeline(tmp_path):
    """Simulate a realistic bundle -> DataBuilder -> run_valuation -> charts + report."""
    mock_bundle = {
        "provider": "lixinger",
        "symbol": "600519",
        "market": "CN",
        "profile": {"stockCode": "600519", "name": "示例消费龙头"},
        "industry_name": "白酒",
        "latest_candle": {"date": "2026-03-25", "close": 1500.0},
        "fundamental_history": [
            {"date": f"2024-01-{i+1:02d}", "pe_ttm": 20.0 + i * 0.5, "pb": 7.0 + i * 0.1, "dyr": 0.032, "mc": 1.88e12, "sp": 1500.0}
            for i in range(20)
        ],
        "fs_history": [
            {
                "date": "2023-12-31",
                "q.ps.oi.t": 145e9, "q.ps.oc.t": 12e9, "q.ps.op.t": 100e9, "q.ps.npatoshopc.t": 74e9, "q.ps.it.t": 25e9,
                "q.bs.c_and_ce.t": 150e9, "q.bs.st_b.t": 0, "q.bs.lt_b.t": 0, "q.bs.bp.t": 0, "q.bs.ll.t": 0.5e9,
                "q.bs.mi.t": 8e9, "q.bs.teatoshopc.t": 215e9, "q.bs.ar.t": 0.5e9, "q.bs.inv.t": 45e9, "q.bs.ap.t": 3e9,
                "q.cfs.ncffoa.t": 66e9, "q.cfs.cpfa_ia_and_ol_ta.t": 5e9, "q.cfs.da.t": 2e9,
            },
            {
                "date": "2024-12-31",
                "q.ps.oi.t": 170e9, "q.ps.oc.t": 14e9, "q.ps.op.t": 118e9, "q.ps.npatoshopc.t": 86e9, "q.ps.it.t": 29e9,
                "q.bs.c_and_ce.t": 170e9, "q.bs.st_b.t": 0, "q.bs.lt_b.t": 0, "q.bs.bp.t": 0, "q.bs.ll.t": 0.6e9,
                "q.bs.mi.t": 9e9, "q.bs.teatoshopc.t": 240e9, "q.bs.ar.t": 0.6e9, "q.bs.inv.t": 50e9, "q.bs.ap.t": 3.5e9,
                "q.cfs.ncffoa.t": 82e9, "q.cfs.cpfa_ia_and_ol_ta.t": 6e9, "q.cfs.da.t": 2.3e9,
            },
        ],
        "peers_raw": [
            {"stockCode": "000858", "pe_ttm": 16.5, "pb": 4.2, "mc": 5.5e11},
            {"stockCode": "000568", "pe_ttm": 15.8, "pb": 4.8, "mc": 2.1e11},
            {"stockCode": "600809", "pe_ttm": 21.0, "pb": 7.5, "mc": 2.5e11},
        ],
        "risk_free_rate": 0.0152,
    }
    inp = build_valuation_input(mock_bundle)
    assert inp["meta"]["currency"] == "CNY"
    assert inp["financials"]["revenue"] == pytest.approx(170000.0)
    assert "cost_of_capital" in inp["assumptions"]
    assert inp["assumptions"]["cost_of_capital"]["risk_free_rate"] == pytest.approx(0.022)  # v3 CN long-term DCF rf floor
    assert "revenue_growth" in inp["scenarios"]["upside"]
    assert "assumptions" not in inp["scenarios"]["upside"]

    outdir = tmp_path / "run_600519"
    cases_root = tmp_path / "cases"
    summary, report_md = run_valuation(inp, outdir=outdir, generate_charts=True, archive_cases_root=cases_root)
    assert summary["qc_status"] in ("PASS", "PASS_WITH_ISSUES")
    # P0-3 & P0-4 verifications
    sc = summary["scenarios"]
    assert sc["upside"]["equity_value"] > sc["base"]["equity_value"] > sc["downside"]["equity_value"]
    assert not any("WACC was missing" in w for w in summary["issues"]["warnings"])
    assert not any("Scenario ordering is inconsistent" in w for w in summary["issues"]["warnings"])
    assert summary["assumption_notes"]["cost_of_capital"]["risk_free_rate"] == pytest.approx(0.022)
    assert (outdir / "football_field.png").exists() and (outdir / "football_field.png").stat().st_size > 5000
    assert (outdir / "sensitivity_heatmap.png").exists() and (outdir / "sensitivity_heatmap.png").stat().st_size > 5000
    assert "## Reverse DCF" in report_md
    assert len(list_snapshots("600519", cases_root)) == 1


def test_snapshot_diff_and_batch_runner(sample_data, tmp_path):
    cases_root = tmp_path / "cases"
    d1 = copy.deepcopy(sample_data)
    d1["meta"]["symbol"] = "600000"
    d1["meta"]["valuation_date"] = "2026-01-15"
    run_valuation(d1, outdir=tmp_path / "r1", generate_charts=False, archive_cases_root=cases_root)

    d2 = copy.deepcopy(sample_data)
    d2["meta"]["symbol"] = "600000"
    d2["meta"]["valuation_date"] = "2026-04-15"
    d2["market"]["current_price"] = 32.0
    d2["financials"]["revenue"] = d2["financials"]["revenue"] * 1.12
    run_valuation(d2, outdir=tmp_path / "r2", generate_charts=False, archive_cases_root=cases_root)

    diff_obj, diff_md = diff_snapshots("600000", cases_root)
    assert diff_obj["old_date"] == "2026-01-15"
    assert diff_obj["new_date"] == "2026-04-15"
    assert "Valuation Diff: 600000" in diff_md

    f1 = tmp_path / "stock1.json"
    f2 = tmp_path / "stock2.json"
    f1.write_text(json.dumps(d1), encoding="utf-8")
    f2.write_text(json.dumps(d2), encoding="utf-8")
    csv_in = tmp_path / "pool.csv"
    csv_in.write_text(f"symbol,market,input_path\n600001,CN,{f1}\n600002,CN,{f2}\n", encoding="utf-8")

    targets = load_batch_targets(csv_in)
    batch_res = run_batch(targets, outdir=tmp_path / "batch_out", run_valuation_fn=run_valuation, generate_charts=False)
    assert len(batch_res["rows"]) == 2
    # P0-6: upside_pct must be populated (not None) and sorted descending
    assert all(r["upside_pct"] is not None for r in batch_res["rows"])
    assert batch_res["rows"][0]["upside_pct"] >= batch_res["rows"][1]["upside_pct"]


def test_p0_financials_model_and_chart(tmp_path):
    """Verify bank/insurance/broker bundles route to financials model (Residual Income + PB) and exclude FCFF."""
    bank_bundle = {
        "provider": "akshare",
        "symbol": "600036",
        "market": "CN",
        "profile": {"stockCode": "600036", "name": "招商银行", "total_shares": 25.22e9},
        "industry_name": "金融-银行-股份制与城商行",
        "latest_candle": {"date": "2026-12-12", "close": 42.5},
        "fundamental_history": [],
        "fs_history": [
            {"date": "2024-12-31", "revenue": 337e9, "ebit": 175e9, "net_income": 148e9, "book_value": 1100e9, "cash": 600e9, "short_term_debt": 200e9, "long_term_debt": 500e9, "operating_cash_flow": 180e9, "capex": 4e9, "da": 10e9},
            {"date": "2025-12-31", "revenue": 345e9, "ebit": 180e9, "net_income": 152e9, "book_value": 1200e9, "cash": 650e9, "short_term_debt": 210e9, "long_term_debt": 520e9, "operating_cash_flow": 190e9, "capex": 4.5e9, "da": 11e9},
        ],
        "peers_raw": [
            {"stockCode": "601398", "pe_ttm": 7.5, "pb": 0.78},
            {"stockCode": "601166", "pe_ttm": 5.5, "pb": 0.55},
            {"stockCode": "000001", "pe_ttm": 5.8, "pb": 0.52},
        ],
        "risk_free_rate": 0.0152,
    }
    inp = build_valuation_input(bank_bundle)
    assert inp["industry_model"]["type"] == "financials"
    assert "dcf" not in inp["model_weights"]
    assert inp["model_weights"]["industry"] == pytest.approx(0.65)

    outdir = tmp_path / "bank_600036"
    summary, _ = run_valuation(inp, outdir=outdir, generate_charts=True)
    assert summary["industry_model"]["type"] == "financials"
    assert summary["industry_equity_value"] > 0
    assert "dcf" not in summary["weights"]
    assert summary["weights"]["industry"] == pytest.approx(0.65)
    tp = summary["market_outputs"]["target_price"]
    # Realistic bank target price near book/residual income (not 2.5x FCFF distortion!)
    assert 20.0 <= tp <= 90.0
    assert (outdir / "football_field.png").exists()


def test_p0_reverse_dcf_inverted_and_non_monotonic():
    """Verify _bisect_solve handles decreasing curves and detects NON_MONOTONIC cleanly."""
    # Strictly decreasing curve: f(g) = 100 - 80 * g; target = 60 -> g = 0.5
    sol, status = _bisect_solve(lambda g: 100.0 - 80.0 * g, target=60.0, lo=-0.35, hi=1.0, increasing=None)
    assert status == "SOLVED"
    assert sol == pytest.approx(0.5, abs=1e-3)

    # Non-monotonic curve peaking at 50 when target is 90 -> NON_MONOTONIC
    sol2, status2 = _bisect_solve(lambda g: 50.0 - 40.0 * (g - 0.2) ** 2, target=90.0, lo=-0.35, hi=1.0, increasing=None)
    assert sol2 is None
    assert status2 == "NON_MONOTONIC"


def test_p0_legacy_nested_scenario_unwrap(sample_data):
    """Ensure calc_scenarios handles both flat and legacy nested {'assumptions': {...}} overrides."""
    norm, assump, _ = _prep(sample_data)
    nested_scens = {
        "upside": {"assumptions": {"revenue_growth": [0.18] * 5, "ebit_margin": [0.26] * 5}},
        "downside": {"assumptions": {"revenue_growth": [0.02] * 5, "ebit_margin": [0.14] * 5}},
    }
    res = calc_scenarios(assump, norm["financials"], norm["balance_sheet"], nested_scens, Issues())
    assert res["upside"]["equity_value"] > res["base"]["equity_value"] > res["downside"]["equity_value"]


def test_p1_expansion_capex_steady_state_convergence():
    """Heavy expansion Capex (e.g. BYD 16% Capex vs 9% D&A, 5% EBIT margin) must NOT produce negative perpetual TV."""
    fin = {"revenue": 800000.0, "ebit": 40000.0, "net_income": 32000.0, "depreciation_amortization": 72000.0}
    bs = {"cash": 30000.0, "debt": 80000.0, "preferred": 0.0, "minority_interest": 10000.0, "non_operating_assets": 20000.0}
    assump = {
        "projection_years": 5,
        "revenue_growth": [0.20, 0.18, 0.15, 0.12, 0.10],
        "ebit_margin": [0.05] * 5,
        "tax_rate": 0.18,
        "da_pct_revenue": 0.09,
        "capex_pct_revenue": 0.16,
        "maintenance_capex_pct_revenue": 0.09,
        "nwc_pct_revenue": 0.10,
        "wacc": 0.085,
        "terminal_growth": 0.025,
    }
    issues = Issues()
    dcf = calc_dcf(fin, bs, assump, issues)
    assert dcf["terminal_value"] > 0
    assert dcf["enterprise_value"] > 0
    assert dcf["equity_value"] > 0


def test_p1_negative_terminal_fcf_and_negative_equity_qc_fail(tmp_path):
    """Structurally loss-making over-leveraged firm must trigger QC FAIL and floor target_price at 0.0."""
    bad_data = {
        "meta": {"company": "困境测试 (999999)", "symbol": "999999", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 5.0, "listing_market": "A"},
        "financials": {"revenue": 10000.0, "ebit": -2000.0, "net_income": -2500.0, "depreciation_amortization": 300.0},
        "balance_sheet": {"cash": 500.0, "debt": 25000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 1000.0},
        "shares": {"basic": 1000.0, "diluted": 1000.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [-0.05] * 5,
            "ebit_margin": [-0.10] * 5,
            "tax_rate": 0.25,
            "da_pct_revenue": 0.03,
            "capex_pct_revenue": 0.05,
            "nwc_pct_revenue": 0.05,
            "wacc": 0.10,
            "terminal_growth": 0.02,
        },
    }
    summary, _ = run_valuation(bad_data, outdir=tmp_path / "distressed", generate_charts=True)
    assert summary["qc_status"] == "FAIL"
    assert len(summary["issues"]["errors"]) >= 1
    assert summary["market_outputs"]["target_price"] == 0.0
    assert (tmp_path / "distressed" / "football_field.png").exists()


def test_p1_turnaround_breakout_vs_cyclical_downturn():
    """Verify turnaround breakout anchors near LTM margin, while cyclical trough does NOT extrapolate boom margin."""
    # Case A: AI chip turnaround (4 loss years, LTM EBIT margin = 36%)
    turnaround_bundle = {
        "provider": "akshare", "symbol": "688256", "market": "CN",
        "profile": {"stockCode": "688256", "name": "扭亏AI芯片", "total_shares": 4.2e8},
        "industry_name": "电子-半导体-集成电路",
        "latest_candle": {"date": "2026-12-12", "close": 500.0},
        "fs_history": [
            {"date": "2022-12-31", "revenue": 7e8, "cost_of_revenue": 3e8, "ebit": -12e8, "net_income": -12e8, "cash": 50e8, "book_value": 60e8},
            {"date": "2023-12-31", "revenue": 7e8, "cost_of_revenue": 3e8, "ebit": -8e8, "net_income": -8e8, "cash": 40e8, "book_value": 55e8},
            {"date": "2024-12-31", "revenue": 12e8, "cost_of_revenue": 5e8, "ebit": -4e8, "net_income": -4e8, "cash": 35e8, "book_value": 52e8},
            {"date": "2025-12-31", "revenue": 60e8, "cost_of_revenue": 25e8, "ebit": 18e8, "net_income": 18e8, "cash": 40e8, "book_value": 75e8},
            {"date": "2026-09-30", "revenue": 95e8, "cost_of_revenue": 38e8, "ebit": 36e8, "net_income": 36e8, "cash": 45e8, "book_value": 120e8},
            {"date": "2025-09-30", "revenue": 40e8, "cost_of_revenue": 16e8, "ebit": 12e8, "net_income": 12e8, "cash": 38e8, "book_value": 68e8},
        ],
        "risk_free_rate": 0.015,
    }
    inp_ta = build_valuation_input(turnaround_bundle)
    assert inp_ta["assumptions"]["ebit_margin"][0] > 0.20  # NOT clamped to 2%!

    # Case B: Distressed real estate (LTM deeply loss-making, high inventory, shrinking revenue)
    re_bundle = {
        "provider": "akshare", "symbol": "000002", "market": "CN",
        "profile": {"stockCode": "000002", "name": "困境房企", "total_shares": 11.9e9},
        "industry_name": "房地产-房地产开发",
        "latest_candle": {"date": "2026-12-12", "close": 3.0},
        "fs_history": [
            {"date": "2022-12-31", "revenue": 500e9, "cost_of_revenue": 400e9, "ebit": 50e9, "net_income": 22e9, "cash": 130e9, "long_term_debt": 200e9, "inventory": 900e9, "book_value": 240e9},
            {"date": "2023-12-31", "revenue": 460e9, "cost_of_revenue": 390e9, "ebit": 30e9, "net_income": 12e9, "cash": 100e9, "long_term_debt": 210e9, "inventory": 700e9, "book_value": 250e9},
            {"date": "2024-12-31", "revenue": 340e9, "cost_of_revenue": 320e9, "ebit": -45e9, "net_income": -49e9, "cash": 80e9, "long_term_debt": 220e9, "inventory": 500e9, "book_value": 200e9},
            {"date": "2025-12-31", "revenue": 220e9, "cost_of_revenue": 230e9, "ebit": -65e9, "net_income": -75e9, "cash": 50e9, "long_term_debt": 210e9, "inventory": 380e9, "book_value": 120e9},
        ],
        "risk_free_rate": 0.015,
    }
    inp_re = build_valuation_input(re_bundle)
    # Year-1 margin must stay negative (not 8%+ historical boom median!)
    assert inp_re["assumptions"]["ebit_margin"][0] < 0.0
    # Credit spread must reflect distress (cost_of_debt > 5%)
    assert inp_re["assumptions"]["cost_of_capital"]["cost_of_debt"] >= 0.05


def test_p1_restricted_cash_reduces_equity_value():
    """Restricted cash must reduce bridge_cash WITHOUT being added back to non_operating_assets."""
    fin = {"revenue": 1000.0, "ebit": 200.0, "net_income": 150.0}
    bs = {"cash": 500.0, "debt": 100.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0}
    shares = {"basic": 100.0, "diluted": 100.0}
    norm_no_rc = normalize_inputs(fin, bs, shares, {"restricted_cash": 0.0}, Issues())
    norm_rc = normalize_inputs(fin, bs, shares, {"restricted_cash": 200.0}, Issues())
    assert norm_rc["balance_sheet"]["cash"] == pytest.approx(300.0)
    assert norm_rc["balance_sheet"]["non_operating_assets"] == pytest.approx(0.0)
    assert norm_rc["normalized_net_debt"] == pytest.approx(norm_no_rc["normalized_net_debt"] + 200.0)


def test_p1_debt_includes_noncurrent_liab_1year():
    row = {
        "date": "2026-09-30",
        "short_term_debt": 100.0,
        "noncurrent_liab_1year": 250.0,
        "long_term_debt": 500.0,
        "bonds_payable": 150.0,
    }
    norm = _normalize_fs_row(row, "akshare")
    assert norm["debt"] == pytest.approx(1000.0)



def test_p1_shrinking_revenue_high_nwc_windfall_guard():
    """Shrinking revenue with high NWC/Rev (e.g. distressed real estate) must not generate fake massive positive FCF windfall."""
    from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input
    from equity_valuation_risk.valuation.core.engine import run_valuation

    bundle = {
        "symbol": "000002",
        "market": "CN",
        "provider": "akshare",
        "company": {"name": "高NWC萎缩测试", "industry": "房地产开发", "currency": "CNY"},
        "quote": {"price": 5.0, "shares": 11930e6, "market_cap": 59650e6, "date": "2026-12-13"},
        "risk_free_rate": 0.015,
        "fs_history": [
            {"date": "2023-12-31", "report_type": "annual", "revenue": 465000e6, "cost_of_revenue": 390000e6, "ebit": 30000e6, "net_income": 12000e6,
             "da": 8000e6, "capex": 10000e6, "ocf": 5000e6, "cash": 90000e6, "short_term_debt": 60000e6, "long_term_debt": 220000e6,
             "accounts_receivable": 150000e6, "inventory": 700000e6, "accounts_payable": 250000e6, "book_value": 250000e6, "minority_interest": 10000e6},
            {"date": "2024-12-31", "report_type": "annual", "revenue": 340000e6, "cost_of_revenue": 310000e6, "ebit": -15000e6, "net_income": -35000e6,
             "da": 7500e6, "capex": 8000e6, "ocf": -2000e6, "cash": 70000e6, "short_term_debt": 80000e6, "long_term_debt": 210000e6,
             "accounts_receivable": 130000e6, "inventory": 600000e6, "accounts_payable": 220000e6, "book_value": 200000e6, "minority_interest": 10000e6},
            {"date": "2025-12-31", "report_type": "annual", "revenue": 240000e6, "cost_of_revenue": 230000e6, "ebit": -20000e6, "net_income": -45000e6,
             "da": 7000e6, "capex": 6000e6, "ocf": -5000e6, "cash": 55000e6, "short_term_debt": 90000e6, "long_term_debt": 200000e6,
             "accounts_receivable": 110000e6, "inventory": 520000e6, "accounts_payable": 200000e6, "book_value": 150000e6, "minority_interest": 10000e6},
        ],
    }
    val_input = build_valuation_input(bundle)
    summary, _ = run_valuation(val_input, generate_charts=False)
    # Shrinking revenue with huge inventory must not produce absurd fake +300% upside
    upside = summary["market_outputs"].get("upside")
    assert upside is None or upside < 1.5


def test_p0_wacc_parameters_and_scenarios_ordering():
    """Changing assumptions.cost_of_capital (beta/rf/erp) must shift WACC and equity value; downside < base < upside must hold."""
    from equity_valuation_risk.valuation.core.engine import run_valuation
    import copy

    base_data = {
        "meta": {"company": "WACC验证公司", "symbol": "600000", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 20.0, "listing_market": "A"},
        "financials": {"revenue": 10000.0, "ebit": 2500.0, "net_income": 2000.0, "depreciation_amortization": 400.0},
        "balance_sheet": {"cash": 3000.0, "debt": 1000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 12000.0},
        "shares": {"basic": 1000.0, "diluted": 1000.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.10, 0.09, 0.08, 0.07, 0.06],
            "ebit_margin": [0.25] * 5,
            "tax_rate": 0.20,
            "da_pct_revenue": 0.04,
            "capex_pct_revenue": 0.05,
            "nwc_pct_revenue": 0.10,
            "terminal_growth": 0.025,
            "cost_of_capital": {
                "risk_free_rate": 0.02,
                "beta": 0.8,
                "equity_risk_premium": 0.055,
                "cost_of_debt": 0.035,
                "target_debt_weight": 0.10,
            },
        },
        "scenarios": {
            "upside": {"revenue_growth": [0.13, 0.12, 0.11, 0.10, 0.09], "ebit_margin": [0.27] * 5, "terminal_growth": 0.03},
            "downside": {"revenue_growth": [0.06, 0.05, 0.04, 0.03, 0.03], "ebit_margin": [0.22] * 5, "terminal_growth": 0.02},
        },
    }
    low_beta_sum, _ = run_valuation(base_data, generate_charts=False)

    high_beta_data = copy.deepcopy(base_data)
    high_beta_data["assumptions"]["cost_of_capital"]["beta"] = 1.4
    high_beta_data["assumptions"]["cost_of_capital"]["equity_risk_premium"] = 0.07
    high_beta_sum, _ = run_valuation(high_beta_data, generate_charts=False)

    assert high_beta_sum["dcf"]["wacc"] > low_beta_sum["dcf"]["wacc"] + 0.03
    assert high_beta_sum["dcf"]["equity_value"] < low_beta_sum["dcf"]["equity_value"]

    sc = low_beta_sum["scenarios"]
    assert sc["downside"]["equity_value"] < low_beta_sum["dcf"]["equity_value"] < sc["upside"]["equity_value"]


def test_missing_comps_and_historical_graceful_degradation():
    """Engine must run cleanly and renormalize weights when comps and historical data are absent."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    minimal = {
        "meta": {"company": "缺失降级测试", "symbol": "000000", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 15.0, "listing_market": "A"},
        "financials": {"revenue": 5000.0, "ebit": 1000.0, "net_income": 800.0, "depreciation_amortization": 200.0},
        "balance_sheet": {"cash": 1000.0, "debt": 500.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 4000.0},
        "shares": {"basic": 500.0, "diluted": 500.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.08] * 5,
            "ebit_margin": [0.20] * 5,
            "tax_rate": 0.25,
            "da_pct_revenue": 0.04,
            "capex_pct_revenue": 0.05,
            "nwc_pct_revenue": 0.08,
            "wacc": 0.09,
            "terminal_growth": 0.025,
        },
        "weights": {"dcf": 0.6, "comps": 0.4},
    }
    summary, _ = run_valuation(minimal, generate_charts=False)
    assert summary["qc_status"] in ("PASS", "PASS_WITH_ISSUES")
    assert abs(summary["weights"].get("dcf", 0.0) - 1.0) < 1e-6
    assert summary["market_outputs"]["target_price"] > 0


def test_v3_subindustry_grouping_and_iqr_outlier_clipping():
    """Hierarchical L3 sub-industry grouping separates White Appliances from Baijiu; IQR clips extreme peer multiples."""
    from equity_valuation_risk.valuation.adapters.akshare_adapter import AkShareAdapter
    from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input

    def _mk_bundle(sym, name, ind, pe, pb):
        return {
            "provider": "akshare",
            "symbol": sym,
            "market": "CN",
            "profile": {"stockCode": sym, "name": name, "total_shares": 1000e6, "quote_pe_ttm": pe, "quote_pb": pb, "quote_total_mv_yi": 1000.0},
            "industry_name": ind,
            "latest_candle": {"date": "2026-12-11", "close": 50.0},
            "fs_history": [
                {"date": "2024-12-31", "revenue": 50000e6, "cost_of_revenue": 35000e6, "ebit": 8000e6, "net_income": 6000e6, "book_value": 30000e6, "cash": 10000e6, "short_term_debt": 2000e6, "long_term_debt": 3000e6, "da": 1500e6, "capex": 1500e6},
                {"date": "2025-12-31", "revenue": 55000e6, "cost_of_revenue": 38000e6, "ebit": 9000e6, "net_income": 6800e6, "book_value": 34000e6, "cash": 12000e6, "short_term_debt": 2000e6, "long_term_debt": 3000e6, "da": 1600e6, "capex": 1600e6},
            ],
            "peers_raw": [],
            "fundamental_history": [],
            "risk_free_rate": 0.02,
        }

    bundles = [
        _mk_bundle("000651", "格力", "家电-白色家电-白色家电", 9.5, 1.8),
        _mk_bundle("000333", "美的", "家电-白色家电-白色家电", 12.0, 2.5),
        _mk_bundle("600690", "海尔", "家电-白色家电-白色家电", 11.5, 2.2),
        _mk_bundle("000921", "海信", "家电-白色家电-白色家电", 10.5, 2.0),
        _mk_bundle("000999", "离群家电", "家电-白色家电-白色家电", 115.0, 25.0),
        _mk_bundle("600519", "茅台", "食品饮料-饮料-白酒", 25.0, 7.5),
        _mk_bundle("000858", "五粮液", "食品饮料-饮料-白酒", 20.0, 5.0),
        _mk_bundle("000568", "老窖", "食品饮料-饮料-白酒", 18.0, 4.5),
    ]
    AkShareAdapter.enrich_bundles_with_peer_comps(bundles, min_peers=3, allow_online_backfill=False)
    gree_peers = {p["stockCode"] for p in bundles[0]["peers_raw"]}
    assert "000333" in gree_peers and "600690" in gree_peers
    assert "600519" not in gree_peers  # Baijiu must not pollute White Appliances

    val_in = build_valuation_input(bundles[0])
    pe_stats = val_in["comps"]["multiples"]["pe"]
    # IQR clipping should prevent 115x outlier from inflating P75 above 15x
    assert pe_stats["p75"] < 15.0
    assert 10.0 <= pe_stats["median"] <= 12.5


def test_v3_fundamental_history_synthesis_and_historical_bands():
    """AkShareAdapter.build_fundamental_history synthesizes 5Y monthly PE/PB/PS and activates historical_anchor."""
    from equity_valuation_risk.valuation.adapters.akshare_adapter import AkShareAdapter
    from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input
    from equity_valuation_risk.valuation.core.engine import run_valuation

    fs_rows = [
        {"date": f"{yr}-12-31", "revenue": 100000e6 * (1.06 ** idx), "cost_of_revenue": 60000e6 * (1.06 ** idx),
         "ebit": 25000e6 * (1.06 ** idx), "net_income": 20000e6 * (1.06 ** idx), "book_value": 80000e6 * (1.08 ** idx),
         "cash": 30000e6, "short_term_debt": 5000e6, "long_term_debt": 5000e6, "da": 3000e6, "capex": 3500e6}
        for idx, yr in enumerate(range(2020, 2026))
    ]
    monthly_prices = [(f"{yr}-{m:02d}-28", 180.0 + idx * 3.0 + (m % 4) * 5.0) for idx, yr in enumerate(range(2021, 2026)) for m in range(1, 13)]
    hist = AkShareAdapter.build_fundamental_history(fs_rows, monthly_prices, total_shares=1000e6, quote_pe_ttm=10.5, quote_pb=2.2)
    assert len(hist) >= 48
    assert all("pe_ttm" in h and "pb" in h and "ps_ttm" in h for h in hist)

    bundle = {
        "provider": "akshare",
        "symbol": "600888",
        "market": "CN",
        "profile": {"stockCode": "600888", "name": "历史分位测试", "total_shares": 1000e6, "quote_pe_ttm": 10.5, "quote_pb": 2.2, "quote_total_mv_yi": 2000.0},
        "industry_name": "食品饮料-乳品-乳品",
        "latest_candle": {"date": "2026-12-11", "close": 200.0},
        "fs_history": fs_rows,
        "fundamental_history": hist,
        "peers_raw": [],
        "risk_free_rate": 0.02,
    }
    val_in = build_valuation_input(bundle)
    assert "pe_ttm" in val_in["historical_valuation"] and "pb" in val_in["historical_valuation"]
    summary, _ = run_valuation(val_in, generate_charts=False)
    ha = summary.get("historical_anchor") or {}
    assert ha.get("composite_price_range") is not None
    assert ha["composite_price_range"]["low_p25"] < ha["composite_price_range"]["high_p75"]


def test_v3_cyclical_peak_normalization_and_capex_floor():
    """Cyclical peak EBIT margin must fade DOWN (not trigger breakout), and low Capex must converge UP toward D&A."""
    from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input
    from equity_valuation_risk.valuation.core.engine import run_valuation

    fs_rows = [
        {"date": "2021-12-31", "revenue": 180000e6, "cost_of_revenue": 150000e6, "ebit": 18000e6, "net_income": 12000e6, "book_value": 100000e6, "cash": 30000e6, "short_term_debt": 10000e6, "long_term_debt": 20000e6, "da": 9000e6, "capex": 3000e6},
        {"date": "2022-12-31", "revenue": 200000e6, "cost_of_revenue": 165000e6, "ebit": 20000e6, "net_income": 14000e6, "book_value": 110000e6, "cash": 35000e6, "short_term_debt": 10000e6, "long_term_debt": 20000e6, "da": 10000e6, "capex": 3200e6},
        {"date": "2023-12-31", "revenue": 210000e6, "cost_of_revenue": 175000e6, "ebit": 19000e6, "net_income": 13000e6, "book_value": 120000e6, "cash": 40000e6, "short_term_debt": 10000e6, "long_term_debt": 20000e6, "da": 10500e6, "capex": 3500e6},
        {"date": "2024-12-31", "revenue": 220000e6, "cost_of_revenue": 180000e6, "ebit": 24000e6, "net_income": 16000e6, "book_value": 130000e6, "cash": 45000e6, "short_term_debt": 10000e6, "long_term_debt": 20000e6, "da": 11000e6, "capex": 3800e6},
        {"date": "2025-12-31", "revenue": 250000e6, "cost_of_revenue": 185000e6, "ebit": 55000e6, "net_income": 38000e6, "book_value": 150000e6, "cash": 60000e6, "short_term_debt": 10000e6, "long_term_debt": 20000e6, "da": 12500e6, "capex": 4000e6},
    ]
    bundle = {
        "provider": "akshare",
        "symbol": "601600",
        "market": "CN",
        "profile": {"stockCode": "601600", "name": "周期铝业测试", "total_shares": 17000e6, "quote_pe_ttm": 8.0, "quote_pb": 1.2, "quote_total_mv_yi": 1800.0},
        "industry_name": "有色金属-基本金属-铝",
        "latest_candle": {"date": "2026-12-11", "close": 10.5},
        "fs_history": fs_rows,
        "fundamental_history": [],
        "peers_raw": [],
        "risk_free_rate": 0.015,
    }
    val_in = build_valuation_input(bundle)
    m_sched = val_in["assumptions"]["ebit_margin"]
    # Must fade DOWN from cyclical peak, never ramp UP
    assert m_sched[0] > m_sched[-1]
    assert m_sched[-1] <= 0.14
    # Risk-free floor >= 2.2% for CN DCF
    assert val_in["assumptions"]["cost_of_capital"]["risk_free_rate"] >= 0.022

    summary, _ = run_valuation(val_in, generate_charts=False)
    proj = summary["dcf"]["projections"]
    # Year 5 Capex must converge UP toward D&A (not stay perpetually at 1.6% vs 5% D&A)
    assert proj["capex"][-1] >= proj["da"][-1] * 0.90


def test_v3_auto_peers_toggle_passthrough():
    """DataBuilder.fetch_and_build forwards auto_peers flag cleanly to AkShareAdapter."""
    from equity_valuation_risk.valuation.adapters.data_builder import DataBuilder

    calls = []
    db = DataBuilder(lixinger_token=None)
    db.lixinger.token = None

    def _fake_fetch(symbol, market="CN", lookback_years=5, auto_peers=False, include_history=True):
        calls.append({"symbol": symbol, "auto_peers": auto_peers, "include_history": include_history})
        return {
            "provider": "akshare",
            "symbol": symbol,
            "market": market,
            "profile": {"stockCode": symbol, "name": "MockCo", "total_shares": 100e6, "quote_pe_ttm": 15.0, "quote_pb": 2.0},
            "industry_name": "家电-白色家电-白色家电",
            "latest_candle": {"date": "2026-12-11", "close": 20.0},
            "fs_history": [{"date": "2025-12-31", "revenue": 1000e6, "cost_of_revenue": 600e6, "ebit": 200e6, "net_income": 150e6, "book_value": 1000e6, "cash": 200e6, "short_term_debt": 50e6, "long_term_debt": 50e6, "da": 40e6, "capex": 45e6}],
            "fundamental_history": [],
            "peers_raw": [{"stockCode": "000001", "name": "Peer1", "pe_ttm": 14.0, "pb": 1.9}] if auto_peers else [],
            "risk_free_rate": 0.022,
        }

    db.akshare.fetch_company_bundle = _fake_fetch
    out_on = db.fetch_and_build("600519", auto_peers=True)
    out_off = db.fetch_and_build("600519", auto_peers=False)
    assert calls[0]["auto_peers"] is True and len(out_on["comps"]["peers"]) == 1
    assert calls[1]["auto_peers"] is False and len(out_off["comps"]["peers"]) == 0


def test_v4_negative_dcf_excluded_and_degraded_to_comps_hist():
    """When DCF equity <= 0 but Comps and Historical P50 are positive, exclude negative DCF and blend Comps(60%) + Hist(40%)."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    data = {
        "meta": {"company": "重资产降级测试 (600011)", "symbol": "600011", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 7.5, "listing_market": "A"},
        "financials": {"revenue": 200000.0, "ebit": 10000.0, "net_income": 8000.0, "depreciation_amortization": 15000.0},
        "balance_sheet": {"cash": 10000.0, "debt": 280000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 80000.0},
        "shares": {"basic": 15000.0, "diluted": 15000.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.01] * 5,
            "ebit_margin": [0.05] * 5,
            "tax_rate": 0.25,
            "da_pct_revenue": 0.075,
            "capex_pct_revenue": 0.12,
            "nwc_pct_revenue": 0.02,
            "wacc": 0.08,
            "terminal_growth": 0.02,
        },
        "comps": {
            "metrics": {"net_income": 8000.0, "book_value": 80000.0},
            "multiples": {
                "pe": {"p25": 10.0, "median": 12.0, "p75": 15.0},
                "pb": {"p25": 1.0, "median": 1.2, "p75": 1.5},
            },
        },
        "historical_valuation": {
            "window_years": 5,
            "pb": {"current": 1.4, "p10": 0.8, "p25": 1.0, "p50": 1.25, "p75": 1.5, "p90": 1.8},
        },
    }
    summary, _ = run_valuation(data, generate_charts=False)
    assert summary["dcf"]["equity_value"] < 0
    assert "dcf" not in summary["weights"]
    assert summary["weights"].get("comps") == pytest.approx(0.6)
    assert summary["weights"].get("historical") == pytest.approx(0.4)
    assert summary["market_outputs"]["target_price"] > 5.0
    assert summary["qc_status"] == "PASS_WITH_ISSUES"
    assert any("excluded from blended target" in w for w in summary["issues"]["warnings"])


def test_v4_size_band_and_financials_anti_software_filter():
    """Size band (0.2x-5.0x) excludes tiny high-PE small caps; financials filter excludes PB > 8.0 pure fintech software."""
    from equity_valuation_risk.valuation.adapters.akshare_adapter import AkShareAdapter

    # 1. Size band test: 1500B SOE should match 500B-2500B peers, NOT 25B small caps with 38x PE
    cands = [
        {"stockCode": "601668", "name": "中国建筑", "_mv_yi": 2200.0, "pe_ttm": 5.5, "pb": 0.6},
        {"stockCode": "601800", "name": "中国交建", "_mv_yi": 1000.0, "pe_ttm": 6.2, "pb": 0.55},
        {"stockCode": "601186", "name": "中国铁建", "_mv_yi": 1100.0, "pe_ttm": 5.8, "pb": 0.5},
        {"stockCode": "002999", "name": "迷你基建1", "_mv_yi": 25.0, "pe_ttm": 38.0, "pb": 3.5},
        {"stockCode": "002998", "name": "迷你基建2", "_mv_yi": 30.0, "pe_ttm": 42.0, "pb": 4.0},
    ]
    res = AkShareAdapter._filter_peers_by_size_and_sector(cands, target_mv_yi=1200.0, is_financial=False, max_peers=5, min_peers=3)
    codes = {r["stockCode"] for r in res}
    assert codes == {"601668", "601800", "601186"}

    # 2. Financials anti-software test: exclude PB > 8.0 fintech software
    fin_cands = [
        {"stockCode": "600030", "name": "中信证券", "_mv_yi": 3500.0, "pe_ttm": 16.0, "pb": 1.4},
        {"stockCode": "601211", "name": "国泰海通", "_mv_yi": 2500.0, "pe_ttm": 15.0, "pb": 1.2},
        {"stockCode": "300033", "name": "同花顺", "_mv_yi": 1800.0, "pe_ttm": 85.0, "pb": 22.0},
        {"stockCode": "300803", "name": "指南针", "_mv_yi": 600.0, "pe_ttm": 95.0, "pb": 18.0},
    ]
    fin_res = AkShareAdapter._filter_peers_by_size_and_sector(fin_cands, target_mv_yi=2800.0, is_financial=True, max_peers=5, min_peers=2)
    fin_codes = {r["stockCode"] for r in fin_res}
    assert fin_codes == {"600030", "601211"}


def test_v4_financials_reverse_dcf_not_applicable_and_dynamic_tv_threshold():
    """Financials skip FCFF Reverse DCF; low-WACC steady-state DCF with TV=81% passes without 75% warning."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    # Low-WACC steady-state non-financial company (WACC=7.0%, g=2.5% -> natural TV/EV ~80%)
    steady = {
        "meta": {"company": "低利率稳健测试", "symbol": "600900", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 30.0, "listing_market": "A"},
        "financials": {"revenue": 80000.0, "ebit": 40000.0, "net_income": 30000.0, "depreciation_amortization": 10000.0},
        "balance_sheet": {"cash": 10000.0, "debt": 50000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 200000.0},
        "shares": {"basic": 24000.0, "diluted": 24000.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.04] * 5,
            "ebit_margin": [0.50] * 5,
            "tax_rate": 0.20,
            "da_pct_revenue": 0.12,
            "capex_pct_revenue": 0.12,
            "nwc_pct_revenue": 0.02,
            "terminal_growth": 0.025,
            "cost_of_capital": {"risk_free_rate": 0.022, "beta": 0.80, "equity_risk_premium": 0.060, "cost_of_debt": 0.035, "target_debt_weight": 0.10},
        },
        "comps": {"metrics": {"net_income": 30000.0}, "multiples": {"pe": {"p25": 18.0, "median": 22.0, "p75": 26.0}}},
        "model_weights": {"dcf": 0.6, "comps": 0.4},
    }
    s_steady, _ = run_valuation(steady, generate_charts=False)
    assert 0.75 < s_steady["dcf"]["terminal_share"] < 0.85
    assert not any("Terminal value exceeds" in w for w in s_steady["issues"]["warnings"])
    assert s_steady["qc_status"] == "PASS"

    # Financials reverse DCF marker
    fin = dict(steady)
    fin["industry_model"] = {"type": "financials", "inputs": {"book_value": 200000.0, "roe": [0.12] * 5, "cost_of_equity": 0.08, "pb_multiple": {"p25": 0.8, "median": 1.0, "p75": 1.2}}}
    fin["model_weights"] = {"industry": 0.65, "comps": 0.35}
    s_fin, _ = run_valuation(fin, generate_charts=False)
    assert s_fin["reverse_dcf"]["status"] == "NOT_APPLICABLE_FINANCIALS"


def test_v4_explicit_capex_progressive_convergence_and_neg_scenario_floor():
    """Progressive Year 1->5 Capex convergence prevents TV>100% distortion; negative-equity scenarios floor at 0."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    # Expansion capex (14%) vs D&A (5%): progressive convergence keeps explicit FCF positive & TV <= 100%
    exp_co = {
        "meta": {"company": "扩张收敛测试", "symbol": "002594", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 70.0, "listing_market": "A"},
        "financials": {"revenue": 700000.0, "ebit": 56000.0, "net_income": 40000.0, "depreciation_amortization": 35000.0},
        "balance_sheet": {"cash": 100000.0, "debt": 60000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 180000.0},
        "shares": {"basic": 3000.0, "diluted": 3000.0},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.10, 0.09, 0.08, 0.07, 0.06],
            "ebit_margin": [0.08] * 5,
            "tax_rate": 0.15,
            "da_pct_revenue": 0.05,
            "capex_pct_revenue": 0.14,
            "maintenance_capex_pct_revenue": 0.084,
            "nwc_pct_revenue": 0.02,
            "wacc": 0.085,
            "terminal_growth": 0.025,
        },
    }
    s_exp, _ = run_valuation(exp_co, generate_charts=False)
    assert 0.0 < s_exp["dcf"]["terminal_share"] < 1.0
    assert s_exp["dcf"]["projections"]["capex"][0] < exp_co["financials"]["revenue"] * 1.10 * 0.14


def test_v5_financials_skip_unused_dcf_warning_and_heatmap(tmp_path):
    """Financials should not emit unused-DCF historical P90 warnings or generate WACC x g FCFF heatmaps."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    bank_bundle = {
        "provider": "akshare",
        "symbol": "601398",
        "market": "CN",
        "profile": {"stockCode": "601398", "name": "工商银行", "total_shares": 356.4e9},
        "industry_name": "金融-银行-国有银行",
        "latest_candle": {"date": "2026-12-14", "close": 8.78},
        "fundamental_history": [
            {"date": f"202{y}-12-31", "pe_ttm": 5.0 + 0.3 * y, "pb": 0.55 + 0.04 * y}
            for y in range(1, 6)
        ],
        "fs_history": [
            {"date": "2024-12-31", "revenue": 850e9, "ebit": 420e9, "net_income": 365e9, "book_value": 4100e9, "cash": 0.0, "short_term_debt": 1000e9, "long_term_debt": 1800e9, "operating_cash_flow": 1500e9, "capex": 10e9, "da": 20e9},
            {"date": "2025-12-31", "revenue": 894e9, "ebit": 448e9, "net_income": 384e9, "book_value": 4370e9, "cash": 0.0, "short_term_debt": 1100e9, "long_term_debt": 1900e9, "operating_cash_flow": 1885e9, "capex": 10e9, "da": 20e9},
        ],
        "peers_raw": [
            {"stockCode": "601288", "pe_ttm": 7.0, "pb": 0.72},
            {"stockCode": "601939", "pe_ttm": 6.5, "pb": 0.68},
            {"stockCode": "601988", "pe_ttm": 6.2, "pb": 0.65},
            {"stockCode": "601328", "pe_ttm": 6.0, "pb": 0.60},
            {"stockCode": "601658", "pe_ttm": 6.8, "pb": 0.66},
        ],
        "risk_free_rate": 0.022,
    }
    inp = build_valuation_input(bank_bundle)
    outdir = tmp_path / "icbc_601398"
    summary, _ = run_valuation(inp, outdir=outdir, generate_charts=True)
    assert summary["industry_model"]["type"] == "financials"
    assert not any("DCF 目标价" in w for w in summary["issues"]["warnings"])
    assert (outdir / "football_field.png").exists()
    assert not (outdir / "sensitivity_heatmap.png").exists()


def test_v5_distressed_pb_only_fallback_and_low_roe_haircut():
    """Loss-making PB-only distressed firms should apply low-ROE PB haircut and shift weights to 25% Comps / 75% Historical."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    data = {
        "meta": {"company": "困境房企测试 (600606)", "symbol": "600606", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 1.12, "listing_market": "A"},
        "financials": {"revenue": 143000.0, "ebit": -21000.0, "net_income": -20000.0, "depreciation_amortization": 2000.0},
        "balance_sheet": {"cash": 17000.0, "debt": 207000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 38000.0},
        "shares": {"basic": 14054.5, "diluted": 14054.5},
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [-0.05] * 5,
            "ebit_margin": [-0.08] * 5,
            "tax_rate": 0.25,
            "da_pct_revenue": 0.014,
            "capex_pct_revenue": 0.02,
            "nwc_pct_revenue": 0.01,
            "wacc": 0.09,
            "terminal_growth": 0.02,
        },
        "comps": {
            "metrics": {"net_income": -20000.0, "book_value": 38000.0},
            "multiples": {
                "pe": {"p25": 8.0, "median": 12.0, "p75": 16.0},
                "pb": {"p25": 1.5, "median": 2.2, "p75": 3.0},
            },
        },
        "historical_valuation": {
            "window_years": 5,
            "pb": {"current": 0.42, "p10": 0.30, "p25": 0.38, "p50": 0.45, "p75": 0.55, "p90": 0.70},
        },
    }
    summary, _ = run_valuation(data, generate_charts=False)
    assert summary["weights"] == {"comps": 0.25, "historical": 0.75}
    # Target price should stay anchored near historical ~1.2-1.4 instead of blowing up to 4.0+
    assert summary["market_outputs"]["target_price"] < 2.0


def test_v6_bank_ke_floor_and_p90_pe_outlier_guard():
    """Verify bank Ke floor (>=10.5%), WACC-tg spread floor (>=4%), and PE P90>60 outlier guard in historical cross-check."""
    from equity_valuation_risk.valuation.core.analytics import calc_historical_valuation_anchor

    # 1. PE P90 > 60 should not mask a much tighter PB P90 upper bound
    data = {
        "balance_sheet": {"book_value": 301134.0},
        "historical_valuation": {
            "window_years": 5,
            "pe_ttm": {"current": 14.0, "p25": 10.0, "p50": 12.0, "p75": 20.0, "p90": 92.45},
            "pb": {"current": 0.36, "p25": 0.45, "p50": 0.57, "p75": 0.65, "p90": 0.72},
        }
    }
    res = calc_historical_valuation_anchor(
        data,
        model_financials={"net_income": 7642.0},
        model_balance_sheet={"book_value": 301134.0},
        diluted_shares=11495.0,
        dcf_target_price=33.38,
    )
    assert res["cross_check_warning"] is not None
    assert "高出历史 P90" in res["cross_check_warning"]

    # 2. Bank Ke floor >= 10.5%
    bank_bundle = {
        "provider": "akshare",
        "symbol": "601166",
        "market": "CN",
        "profile": {"stockCode": "601166", "name": "兴业银行", "total_shares": 21.16e9},
        "industry_name": "金融-银行-股份制与城商行",
        "latest_candle": {"date": "2026-12-14", "close": 19.38},
        "fs_history": [
            {"date": "2025-12-31", "revenue": 210e9, "ebit": 100e9, "net_income": 77e9, "book_value": 900e9, "cash": 0.0, "short_term_debt": 100e9, "long_term_debt": 200e9, "operating_cash_flow": 120e9, "capex": 3e9, "da": 5e9},
        ],
        "peers_raw": [{"stockCode": "600036", "pe_ttm": 7.0, "pb": 0.7}],
        "risk_free_rate": 0.022,
    }
    inp = build_valuation_input(bank_bundle)
    assert inp["industry_model"]["inputs"]["cost_of_equity"] >= 0.105


def test_v7_thin_margin_non_recurring_and_st_qc_guard():
    """Verify thin-margin traders keep real <2% EBIT margin, non-recurring gain > revenue is clamped, and ST names never get clean PASS."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    # 1. Thin-margin commodity trader (0.5% EBIT margin must NOT be floored up to 2.0%)
    trader_bundle = {
        "provider": "akshare",
        "symbol": "600057",
        "market": "CN",
        "profile": {"stockCode": "600057", "name": "厦门象屿", "total_shares": 2.8e9},
        "industry_name": "交通运输-物流-物流综合",
        "latest_candle": {"date": "2026-12-14", "close": 6.12},
        "fs_history": [
            {"date": "2023-12-31", "revenue": 450e9, "ebit": 2.3e9, "net_income": 1.5e9, "book_value": 20e9, "cash": 15e9, "short_term_debt": 10e9, "long_term_debt": 10e9, "operating_cash_flow": 3e9, "capex": 1e9, "da": 0.8e9},
            {"date": "2024-12-31", "revenue": 420e9, "ebit": 2.2e9, "net_income": 1.3e9, "book_value": 21e9, "cash": 18e9, "short_term_debt": 11e9, "long_term_debt": 11e9, "operating_cash_flow": 3e9, "capex": 1e9, "da": 0.8e9},
        ],
        "peers_raw": [{"stockCode": "600153", "pe_ttm": 10.0, "pb": 0.9}],
        "risk_free_rate": 0.022,
    }
    inp_trader = build_valuation_input(trader_bundle)
    assert inp_trader["assumptions"]["ebit_margin"][0] < 0.01

    # 2. One-off non-recurring gain (EBIT & NI > revenue) must NOT trigger 55% margin or PE comps
    oneoff_bundle = {
        "provider": "akshare",
        "symbol": "002582",
        "market": "CN",
        "profile": {"stockCode": "002582", "name": "好想你", "total_shares": 0.45e9},
        "industry_name": "食品饮料-食品-食品综合",
        "latest_candle": {"date": "2026-12-14", "close": 9.98},
        "fs_history": [
            {"date": "2023-12-31", "revenue": 1.5e9, "ebit": 0.05e9, "net_income": 0.03e9, "book_value": 3.5e9, "cash": 0.9e9, "short_term_debt": 0.5e9, "long_term_debt": 0.5e9, "operating_cash_flow": 0.1e9, "capex": 0.05e9, "da": 0.08e9},
            {"date": "2024-12-31", "revenue": 1.3e9, "ebit": 2.69e9, "net_income": 2.04e9, "book_value": 4.0e9, "cash": 0.9e9, "short_term_debt": 0.5e9, "long_term_debt": 0.6e9, "operating_cash_flow": 0.1e9, "capex": 0.05e9, "da": 0.08e9},
        ],
        "peers_raw": [{"stockCode": "002557", "pe_ttm": 20.0, "pb": 2.0}],
        "risk_free_rate": 0.022,
    }
    inp_oneoff = build_valuation_input(oneoff_bundle)
    assert inp_oneoff["assumptions"]["ebit_margin"][0] <= 0.15
    assert "pe" not in inp_oneoff["comps"]["multiples"]

    # 3. ST stock name must never get clean QC PASS
    st_data = {
        "meta": {"company": "*ST测试 (000999)", "symbol": "000999", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 2.0, "listing_market": "A"},
        "financials": {"revenue": 1000.0, "ebit": 100.0, "net_income": 80.0, "depreciation_amortization": 40.0},
        "balance_sheet": {"cash": 200.0, "debt": 100.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 800.0},
        "shares": {"basic": 500.0, "diluted": 500.0},
        "assumptions": {"projection_years": 5, "revenue_growth": [0.03]*5, "ebit_margin": [0.10]*5, "tax_rate": 0.25, "da_pct_revenue": 0.04, "capex_pct_revenue": 0.04, "nwc_pct_revenue": 0.02, "wacc": 0.09, "terminal_growth": 0.02},
    }
    summary_st, _ = run_valuation(st_data, generate_charts=False)
    assert summary_st["qc_status"] != "PASS"
    assert any("ST/*ST" in w for w in summary_st["issues"]["warnings"])


def test_v8_bse_minority_hist_and_insolvent_guards():
    """Verify v8 fixes: BSE 920xxx routing, fair-value minority deduction, distorted hist pe_ttm filter, insolvent floor."""
    from equity_valuation_risk.forensics.adapters.financial_fetcher import normalize_cn_symbol
    from equity_valuation_risk.valuation.core.analytics import calc_historical_valuation_anchor
    from equity_valuation_risk.valuation.core.engine import ev_to_equity, run_valuation

    # 1. BSE 920xxx must map to BJ, not SH
    assert normalize_cn_symbol("920156") == ("920156", "920156.BJ", "BJ920156")
    assert normalize_cn_symbol("900901") == ("900901", "900901.SH", "SH900901")

    # 2. Fair-value pro-rata minority interest deduction when MI/BV >= 25%
    eq_high_mi = ev_to_equity(
        50000.0,
        {"cash": 10000.0, "debt": 8000.0, "preferred": 0.0, "minority_interest": 6000.0, "non_operating_assets": 0.0, "book_value": 14000.0},
    )
    # Total consolidated equity = 52000; MI share = 6000 / 20000 = 30% -> 15600 deducted -> 36400
    assert eq_high_mi == pytest.approx(36400.0)

    # 3. Distorted historical pe_ttm (p50 > 50) excluded from composite_price_range when pb exists
    ha = calc_historical_valuation_anchor(
        {
            "historical_valuation": {
                "window_years": 5,
                "pe_ttm": {"current": 5.8, "p25": 70.0, "p50": 85.0, "p75": 92.0, "p90": 96.0},
                "pb": {"current": 1.0, "p25": 1.3, "p50": 1.5, "p75": 1.7, "p90": 1.8},
            }
        },
        {"net_income": 500.0},
        {"book_value": 3000.0},
        diluted_shares=600.0,
    )
    # Only PB (3000 * 1.5 / 600 = 7.5) should enter composite mid_p50, not distorted PE (85 * 500 / 600 = 70.8)
    assert ha["composite_price_range"]["mid_p50"] == pytest.approx(7.5)

    # 4. Insolvent (negative BV) loss-making firm with negative MI must floor to 0 and FAIL
    insolvent_data = {
        "meta": {"company": "*ST测试 (000838)", "symbol": "000838", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 0.8, "listing_market": "A"},
        "financials": {"revenue": 180.0, "ebit": -10.0, "net_income": -15.0, "depreciation_amortization": 10.0},
        "balance_sheet": {"cash": 60.0, "debt": 340.0, "preferred": 0.0, "minority_interest": -58.0, "non_operating_assets": 150.0, "book_value": -90.0},
        "shares": {"basic": 1100.0, "diluted": 1100.0},
        "assumptions": {
            "projection_years": 5, "revenue_growth": [-0.02]*5, "ebit_margin": [-0.02, 0.0, 0.01, 0.02, 0.02],
            "tax_rate": 0.25, "da_pct_revenue": 0.05, "capex_pct_revenue": 0.02, "nwc_pct_revenue": 0.0,
            "wacc": 0.08, "terminal_growth": 0.02,
        },
        "comps": {"metrics": {}, "multiples": {}},
    }
    summ, _ = run_valuation(insolvent_data, generate_charts=False)
    assert summ["market_outputs"]["target_price"] == pytest.approx(0.0)
    assert summ["qc_status"] == "FAIL"


def test_v9_windfall_penny_st_and_no_price_guards():
    """Verify v9 fixes: one-off >25pct margin windfall clamp (3Y & 2Y), penny-ST PB trap cap, missing price FAIL."""
    from equity_valuation_risk.valuation.adapters.data_builder import (
        build_valuation_input,
    )
    from equity_valuation_risk.valuation.core.engine import run_valuation

    # 1a. One-off windfall on 3Y annuals (LTM EBIT margin 55% vs ~3% historical) actually triggers clamp and drops PE while keeping PB
    bundle_3y = {
        "provider": "akshare",
        "symbol": "600841",
        "market": "CN",
        "profile": {"stockCode": "600841", "name": "重整测试", "total_shares": 1.6e9},
        "industry_name": "交运设备-汽车-汽车零部件",
        "latest_candle": {"date": "2026-12-14", "close": 4.82},
        "fs_history": [
            {"date": "2023-12-31", "revenue": 6.0e9, "ebit": 1.8e8, "net_income": 1.2e8, "book_value": 5.0e9, "cash": 1.0e9, "short_term_debt": 5.0e8},
            {"date": "2024-12-31", "revenue": 6.1e9, "ebit": 1.5e8, "net_income": 1.0e8, "book_value": 5.1e9, "cash": 1.0e9, "short_term_debt": 5.0e8},
            {"date": "2025-12-31", "revenue": 6.2e9, "ebit": 3.4e9, "net_income": 3.3e9, "book_value": 6.5e9, "cash": 1.5e9, "short_term_debt": 5.0e7},
        ],
        "peers_raw": [
            {"stockCode": "600001", "pe_ttm": 15.0, "pb": 1.2},
            {"stockCode": "600002", "pe_ttm": 20.0, "pb": 1.6},
            {"stockCode": "600003", "pe_ttm": 25.0, "pb": 2.0},
        ],
        "risk_free_rate": 0.022,
    }
    inp = build_valuation_input(bundle_3y)
    assert any("非经常性损益" in note for note in inp["source_notes"])
    assert max(inp["assumptions"]["ebit_margin"]) <= 0.05
    assert "pe" not in inp["comps"]["multiples"]
    assert "pb" in inp["comps"]["multiples"]

    # 1b. One-off windfall on 2Y annuals (48% vs 3%) must NOT be masked by including current year in median
    bundle_2y = dict(bundle_3y)
    bundle_2y["fs_history"] = [
        {"date": "2024-12-31", "revenue": 6.0e9, "ebit": 1.8e8, "net_income": 1.2e8, "book_value": 5.0e9, "cash": 1.0e9, "short_term_debt": 5.0e8},
        {"date": "2025-12-31", "revenue": 6.2e9, "ebit": 2.98e9, "net_income": 2.4e9, "book_value": 6.5e9, "cash": 1.5e9, "short_term_debt": 5.0e7},
    ]
    inp_2y = build_valuation_input(bundle_2y)
    assert any("非经常性损益" in note for note in inp_2y["source_notes"])
    assert max(inp_2y["assumptions"]["ebit_margin"]) <= 0.05
    assert "pe" not in inp_2y["comps"]["multiples"]

    # 2. Penny ST loss-maker with negative DCF must be capped <= 50% of current price (no +600% PB trap)
    st_data = {
        "meta": {"company": "*ST东珠 (603359)", "symbol": "603359", "currency": "CNY", "unit_scale": "millions"},
        "market": {"current_price": 0.50, "listing_market": "A"},
        "financials": {"revenue": 164.0, "ebit": -1100.0, "net_income": -1096.0, "depreciation_amortization": 10.0},
        "balance_sheet": {"cash": 100.0, "debt": 330.0, "preferred": 0.0, "minority_interest": 50.0, "non_operating_assets": 0.0, "book_value": 1370.0},
        "shares": {"basic": 446.0, "diluted": 446.0},
        "assumptions": {
            "projection_years": 5, "revenue_growth": [-0.05]*5, "ebit_margin": [-0.50]*5,
            "tax_rate": 0.25, "da_pct_revenue": 0.05, "capex_pct_revenue": 0.05, "nwc_pct_revenue": 0.02,
            "wacc": 0.08, "terminal_growth": 0.02,
        },
        "comps": {"metrics": {"book_value": 1370.0}, "multiples": {"pb": {"p25": 0.8, "median": 1.0, "p75": 1.2}}},
        "historical_valuation": {"window_years": 5, "pb": {"current": 0.2, "p25": 1.0, "p50": 1.2, "p75": 1.5, "p90": 2.0}},
    }
    summ, _ = run_valuation(st_data, generate_charts=False)
    assert summ["market_outputs"]["target_price"] <= 0.26
    assert summ["market_outputs"]["upside"] <= -0.49

    # 3. Missing current_price must produce QC=FAIL
    no_px = dict(st_data)
    no_px["market"] = {"current_price": None, "listing_market": "A"}
    summ2, _ = run_valuation(no_px, generate_charts=False)
    assert summ2["qc_status"] == "FAIL"


def test_v9_audit_hardening_downside_monotonic_st_english_and_symbol_norm():
    """Verify post-v9 audit fixes: monotonic downside margin on thin-margin/cyclical firms, no English ST false positives, PB alias haircut, market=None safety, prefix symbol norm."""
    from equity_valuation_risk.valuation.adapters.akshare_adapter import (
        _normalize_cn_code,
    )
    from equity_valuation_risk.valuation.adapters.data_builder import (
        build_valuation_input,
    )
    from equity_valuation_risk.valuation.core.engine import run_valuation

    # 1. Thin-margin trader downside margin must stay strictly below base margin (no scenario inversion!)
    trader_bundle = {
        "provider": "akshare",
        "symbol": "600057",
        "market": "CN",
        "profile": {"stockCode": "600057", "name": "厦门象屿", "total_shares": 2.8e9},
        "industry_name": "交通运输-物流-物流综合",
        "latest_candle": {"date": "2026-12-14", "close": 6.12},
        "fs_history": [
            {"date": "2023-12-31", "revenue": 450e9, "ebit": 2.3e9, "net_income": 1.5e9, "book_value": 20e9, "cash": 15e9, "short_term_debt": 10e9, "long_term_debt": 10e9, "operating_cash_flow": 3e9, "capex": 1e9, "da": 0.8e9},
            {"date": "2024-12-31", "revenue": 420e9, "ebit": 2.2e9, "net_income": 1.3e9, "book_value": 21e9, "cash": 18e9, "short_term_debt": 11e9, "long_term_debt": 11e9, "operating_cash_flow": 3e9, "capex": 1e9, "da": 0.8e9},
        ],
        "peers_raw": [{"stockCode": "600153", "pe_ttm": 10.0, "pb": 0.9}],
        "risk_free_rate": 0.022,
    }
    inp_trader = build_valuation_input(trader_bundle)
    base_m = inp_trader["assumptions"]["ebit_margin"]
    down_m = inp_trader["scenarios"]["downside"]["ebit_margin"]
    up_m = inp_trader["scenarios"]["upside"]["ebit_margin"]
    assert all(d < b < u for d, b, u in zip(down_m, base_m, up_m, strict=True))

    # 2. Thin-margin cyclical firm (0.8% EBIT margin) must NOT have Year 1 floored up to 2.0%
    cyc_thin_bundle = dict(trader_bundle)
    cyc_thin_bundle["industry_name"] = "基础化工-钢铁-普钢"
    inp_cyc = build_valuation_input(cyc_thin_bundle)
    assert inp_cyc["assumptions"]["ebit_margin"][0] < 0.01

    # 3. English company name starting with "St" (e.g. Starbucks) must NOT trigger A-share ST/*ST warning
    sbux = {
        "meta": {"company": "Starbucks Corporation (SBUX)", "symbol": "SBUX", "currency": "USD", "unit_scale": "millions"},
        "market": {"current_price": 90.0, "listing_market": "US"},
        "financials": {"revenue": 36000.0, "ebit": 5400.0, "net_income": 3800.0, "depreciation_amortization": 1500.0},
        "balance_sheet": {"cash": 3500.0, "debt": 15000.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0, "book_value": 5000.0},
        "shares": {"basic": 1130.0, "diluted": 1140.0},
        "assumptions": {
            "projection_years": 5, "revenue_growth": [0.05]*5, "ebit_margin": [0.15]*5,
            "tax_rate": 0.21, "da_pct_revenue": 0.04, "capex_pct_revenue": 0.05, "nwc_pct_revenue": 0.01,
            "wacc": 0.085, "terminal_growth": 0.025,
        },
    }
    summ_sbux, _ = run_valuation(sbux, generate_charts=False)
    assert not any("ST/*ST" in w for w in summ_sbux["issues"]["warnings"])

    # 4. market=None must not crash run_valuation, and p_b alias must apply low-ROE haircut
    pb_alias_data = {
        "meta": {"company": "低ROE测试 (600000)", "symbol": "600000", "currency": "CNY", "unit_scale": "millions"},
        "market": None,
        "financials": {"revenue": 1000.0, "ebit": -50.0, "net_income": -60.0, "depreciation_amortization": 20.0},
        "balance_sheet": {"cash": 100.0, "debt": 200.0, "preferred": 0.0, "minority_interest": 0.0, "non_operating_assets": 0.0},
        "shares": {"basic": 100.0, "diluted": 100.0},
        "assumptions": {
            "projection_years": 5, "revenue_growth": [0.0]*5, "ebit_margin": [-0.05]*5,
            "tax_rate": 0.25, "da_pct_revenue": 0.02, "capex_pct_revenue": 0.02, "nwc_pct_revenue": 0.0,
            "wacc": 0.09, "terminal_growth": 0.02,
        },
        "comps": {
            "metrics": {"book_value": 1000.0},
            "multiples": {"p_b": {"p25": 1.0, "median": 2.0, "p75": 3.0}},
        },
    }
    summ_pb, _ = run_valuation(pb_alias_data, generate_charts=False)
    # 2.0 * 0.30 (low-ROE floor) * 1000.0 = 600.0 instead of unadjusted 2000.0
    assert summ_pb["comps"]["summary"]["equity_median"] == pytest.approx(600.0)

    # 5. Prefix and suffix symbol normalization in AkShareAdapter
    assert _normalize_cn_code("BJ920156") == ("920156", "BJ")
    assert _normalize_cn_code("920156.BJ") == ("920156", "BJ")
    assert _normalize_cn_code("sh600519") == ("600519", "SH")
    assert _normalize_cn_code("000001.sz") == ("000001", "SZ")

