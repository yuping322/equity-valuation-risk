"""Comprehensive unit & regression test suite for Fundamental Forensics v2.0."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from equity_valuation_risk.common.paths import forensics_contracts_dir, forensics_examples_dir

import jsonschema
import pytest

from equity_valuation_risk.forensics.adapters.financial_fetcher import assemble_forensics_input, merge_risk_monitor_signals, normalize_cn_symbol
from equity_valuation_risk.forensics.engine.combos import compute_combo_score
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.graph import build_monitor_plan, build_red_flag_graph, build_scorecard
from equity_valuation_risk.forensics.engine.scoring import (
    PointSignal,
    band,
    classify_sector_profile,
    compute_fragility_score,
    score_cash_debt_paradox,
    score_ocf_ni_quadrant,
)


# ---------------------------------------------------------------------------
# 1. P0 Bug Regression: Reverse Threshold & Legacy Compatibility
# ---------------------------------------------------------------------------

def test_reverse_threshold_bug_fixed():
    """Verify ocf_ni_risk with safe=1.0, danger=0.4 no longer returns 0.0."""
    sig = PointSignal("ocf_ni_risk", value=0.62, safe_threshold=1.0, danger_threshold=0.4, weight=1.2)
    sc = sig.score()
    assert pytest.approx(sc, abs=0.05) == 63.33

    # Boundary checks
    assert PointSignal("ocf_ni_risk", 1.2, 1.0, 0.4).score() == 0.0
    assert PointSignal("ocf_ni_risk", 0.4, 1.0, 0.4).score() == 100.0
    assert PointSignal("ocf_ni_risk", 0.1, 1.0, 0.4).score() == 100.0

    # Legacy constructor compatibility
    leg = PointSignal.from_legacy("ocf_ni_risk", 0.62, False, 1.0, 0.4, 1.2)
    assert pytest.approx(leg.score(), abs=0.05) == 63.33


def test_sample_input_revives_ocf_and_combos():
    """Legacy sample_input.json must now compute non-zero ocf_ni_risk and fire combos."""
    sample_path = forensics_examples_dir() / "sample_input.json"
    payload = json.loads(sample_path.read_text(encoding="utf-8"))
    points, score, details = compute_fragility_score(payload)

    assert points["ocf_ni_risk"] == pytest.approx(63.33, abs=0.1)
    assert "working_capital_deterioration_combo" in details["combo_triggers"]
    assert "narrative_reality_combo" in details["combo_triggers"]
    assert score >= 65.0


# ---------------------------------------------------------------------------
# 2. Four-Quadrant OCF/NI Matrix (Double-Negative Trap Prevention)
# ---------------------------------------------------------------------------

def test_ocf_ni_four_quadrants():
    # Q1: Healthy (NI > 0, OCF >= NI)
    assert score_ocf_ni_quadrant(ocf=120, net_income=100) == 0.0
    # Q2: Weak cash conversion (NI > 0, 0 < OCF < NI)
    assert score_ocf_ni_quadrant(ocf=62, net_income=100) == pytest.approx(63.33, abs=0.1)
    # Q3: Paper profit, negative cash flow (NI > 0, OCF < 0)
    assert score_ocf_ni_quadrant(ocf=-10, net_income=100) == 100.0
    # Q4a: Double-negative trap (NI < 0, OCF < 0 -> naive ratio +2.5 would have scored 0!)
    assert score_ocf_ni_quadrant(ocf=-250, net_income=-100) == 100.0
    assert score_ocf_ni_quadrant(ocf=-20, net_income=-100) == 95.0
    # Q4b: Accounting loss but positive OCF -> moderate warning, not critical
    assert score_ocf_ni_quadrant(ocf=50, net_income=-100) == 45.0


# ---------------------------------------------------------------------------
# 3. PointSignal.weight Honored & Cash-Debt Paradox
# ---------------------------------------------------------------------------

def test_weights_affect_combo_score():
    pts = {"a": 100.0, "b": 0.0}
    c_heavy_a, _ = compute_combo_score(pts, {"a": 3.0, "b": 1.0})
    c_heavy_b, _ = compute_combo_score(pts, {"a": 1.0, "b": 3.0})
    assert c_heavy_a == 75.0
    assert c_heavy_b == 25.0


def test_cash_debt_paradox_scoring():
    # Normal cash-rich low-debt company (like Moutai) -> 0
    assert score_cash_debt_paradox(cash_to_assets_pct=55.0, interest_debt_to_assets_pct=2.0) == 0.0
    # Normal leveraged low-cash company -> 0
    assert score_cash_debt_paradox(cash_to_assets_pct=8.0, interest_debt_to_assets_pct=45.0) == 0.0
    # Classic Kangmei-style simultaneous high cash & high debt + yield spread inversion
    paradox_high = score_cash_debt_paradox(
        cash_to_assets_pct=34.0,
        interest_debt_to_assets_pct=42.0,
        interest_yield_spread_pct=4.5,
    )
    assert paradox_high is not None and paradox_high >= 80.0


# ---------------------------------------------------------------------------
# 4. All 6 Combo Triggers
# ---------------------------------------------------------------------------

def test_all_six_combo_triggers():
    pts = {
        "receivables_risk": 70.0,
        "ocf_ni_risk": 75.0,
        "inventory_risk": 60.0,
        "pledge_risk": 65.0,
        "insider_risk": 60.0,
        "goodwill_risk": 65.0,
        "hype_gap_risk": 70.0,
        "cash_debt_paradox_risk": 70.0,
        "cash_short_debt_risk": 65.0,
        "other_rece_risk": 70.0,
    }
    _, triggers = compute_combo_score(pts)
    expected = {
        "working_capital_deterioration_combo",
        "governance_liquidity_combo",
        "impairment_pressure_combo",
        "narrative_reality_combo",
        "cash_debt_paradox_combo",
        "tunneling_stress_combo",
    }
    assert set(triggers) == expected


# ---------------------------------------------------------------------------
# 5. Sector Profile Routing (FINANCIAL & CONTRACT_HEAVY vs STANDARD)
# ---------------------------------------------------------------------------

def test_sector_profile_classification():
    assert classify_sector_profile("金融-银行-股份制与城商行", "招商银行") == "FINANCIAL"
    assert classify_sector_profile("房地产-房地产开发", "万科A") == "CONTRACT_HEAVY"
    assert classify_sector_profile("国防与装备-航空航天装备", "中航西飞") == "DEFENSE_SEASONAL"
    assert classify_sector_profile("食品饮料-饮料-白酒", "贵州茅台") == "STANDARD"


def test_financial_profile_skips_manufacturing_false_alarms():
    bank_payload = {
        "symbol": "600036.SH",
        "name": "招商银行",
        "market": "CN",
        "industry_name": "金融-银行-股份制与城商行",
        "signals": {
            "net_income_ltm": 146e9,
            "ocf_ltm": -50e9,  # Banks routinely have volatile OCF from deposit/loan shifts
            "debt_to_assets_pct": 91.5,  # Normal for banks!
            "goodwill_to_equity_pct": 1.2,
            "st_delist_risk_score": 0.0,
        },
    }
    points, score, details = compute_fragility_score(bank_payload)
    assert details["sector_profile"] == "FINANCIAL"
    assert "debt_assets_risk" not in points
    assert "ocf_ni_risk" not in points
    assert score < 15.0
    gate = build_forensics_gate(bank_payload, score, details)
    assert gate["gate_action"] == "PASS"


def test_contract_heavy_relaxes_ar_but_keeps_short_debt_sharp():
    payload = {
        "symbol": "000002.SZ",
        "name": "万科A",
        "market": "CN",
        "industry_name": "房地产-房地产开发",
        "signals": {
            "receivables_to_revenue_pct": 20.0,
            "ocf_ltm": -2.2e9,
            "net_income_ltm": -23.9e9,
            "cash_to_short_debt": 0.28,
            "other_receivables_to_assets_pct": 18.3,
            "debt_to_assets_pct": 78.0,
            "st_delist_risk_score": 0.0,
        },
    }
    points, score, details = compute_fragility_score(payload)
    assert details["sector_profile"] == "CONTRACT_HEAVY"
    assert points["receivables_risk"] == 0.0  # Relaxed for CONTRACT_HEAVY (safe=25)
    assert points["ocf_ni_risk"] >= 95.0  # Double-negative caught!
    assert points["cash_short_debt_risk"] == 100.0
    assert "tunneling_stress_combo" in details["combo_triggers"]
    gate = build_forensics_gate(payload, score, details)
    assert gate["gate_action"] == "VETO"
    assert gate["is_blacklisted"] is True


# ---------------------------------------------------------------------------
# 6. Missing Optional Dimensions Do Not Dilute Score
# ---------------------------------------------------------------------------

def test_missing_external_dimensions_renormalized():
    """Pure financial-statement scan without pledge/insider/hype should not be diluted by 0s."""
    payload = {
        "symbol": "300XXX.SZ",
        "market": "CN",
        "signals": {
            "receivables_to_revenue_pct": 45.0,
            "ocf_ltm": -50e6,
            "net_income_ltm": 100e6,
            "inventory_growth_yoy_pct": 45.0,
            "goodwill_to_equity_pct": 65.0,
            "cash_to_short_debt": 0.4,
            "st_delist_risk_score": 0.0,
        },
    }
    _, score, details = compute_fragility_score(payload)
    assert "GV" in details["missing_dimensions"]
    assert "NG" in details["missing_dimensions"]
    assert details["subscores"]["GV"] is None
    assert score >= 80.0


# ---------------------------------------------------------------------------
# 7. Dynamic Graph, Monitor Plan, Gate Contract & Presets
# ---------------------------------------------------------------------------

def test_dynamic_graph_monitor_and_gate_schema():
    payload = {
        "as_of_date": "2026-12-13",
        "symbol": "002XXX.SZ",
        "name": "测试科技",
        "market": "CN",
        "signals": {
            "receivables_to_revenue_pct": 38.0,
            "ocf_ltm": 20e6,
            "net_income_ltm": 100e6,
            "goodwill_to_equity_pct": 52.0,
            "cash_to_short_debt": 0.7,
            "st_delist_risk_score": 0.0,
        },
        "mitigants": {"credit": 3.0, "notes": ["大股东承诺不减持"]},
    }
    _, score, details = compute_fragility_score(payload)
    graph = build_red_flag_graph(payload, score, details)
    plan = build_monitor_plan(payload, score, details)
    gate_std = build_forensics_gate(payload, score, details, preset="standard")
    gate_sc = build_forensics_gate(payload, score, details, preset="strict_smallcap")

    # Graph has dynamic goodwill node + invalidates mitigant edge
    node_ids = {n["id"] for n in graph["nodes"]}
    assert "ev_goodwill_risk" in node_ids
    assert "ev_ocf_ni_risk" in node_ids
    assert any(e["relation"] == "invalidates" for e in graph["edges"])

    # Monitor plan includes goodwill and ocf watch items
    watch_signals = {w["signal"] for w in plan["watch_items"]}
    assert "ocf_ni_risk" in watch_signals
    assert "goodwill_risk" in watch_signals

    # Validate gate against official JSON schema
    gate_schema = json.loads((forensics_contracts_dir() / "forensics-gate.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(instance=gate_std, schema=gate_schema)
    jsonschema.validate(instance=gate_sc, schema=gate_schema)

    # strict_smallcap should be at least as strict as standard
    order = {"PASS": 0, "WATCH": 1, "REDUCE": 2, "VETO": 3}
    assert order[gate_sc["gate_action"]] >= order[gate_std["gate_action"]]


# ---------------------------------------------------------------------------
# 8. Adapter Assembly, Risk-Monitor Merge & CLI Smoke
# ---------------------------------------------------------------------------

def test_adapter_assembly_and_risk_monitor_merge():
    code, secucode, em = normalize_cn_symbol("2")
    assert (code, secucode, em) == ("000002", "000002.SZ", "SZ000002")

    fake_bundle = {
        "provider": "unit_test",
        "code": "600999",
        "secucode": "600999.SH",
        "name": "*ST测试",
        "industry_name": "机械设备",
        "fs_rows": [
            {
                "date": "2025-09-30",
                "revenue": 1000.0,
                "net_income": 50.0,
                "operating_cash_flow": 40.0,
                "receivables": 200.0,
                "inventory": 150.0,
            },
            {
                "date": "2025-12-31",
                "revenue": 1400.0,
                "net_income": 60.0,
                "operating_cash_flow": 30.0,
                "receivables": 260.0,
                "inventory": 180.0,
            },
            {
                "date": "2026-09-30",
                "revenue": 800.0,
                "net_income": -120.0,
                "operating_cash_flow": -90.0,
                "receivables": 350.0,
                "other_receivables": 120.0,
                "inventory": 240.0,
                "goodwill": 300.0,
                "cash": 80.0,
                "short_loan": 200.0,
                "noncurrent_liab_1year": 100.0,
                "long_loan": 100.0,
                "bonds_payable": 0.0,
                "total_assets": 1000.0,
                "total_liabilities": 850.0,
                "total_parent_equity": 150.0,
            },
        ],
    }
    assembled = assemble_forensics_input(fake_bundle, as_of_date="2026-12-13")
    assert assembled["signals"]["st_delist_risk_score"] == 90.0
    assert assembled["signals"]["ar_rev_scissors_pct"] == pytest.approx(95.0, abs=0.5)
    assert assembled["signals"]["cash_to_short_debt"] == pytest.approx(0.267, abs=0.01)

    merged = merge_risk_monitor_signals(
        assembled,
        {"dimensions": {"equity_pledge": {"value": 30.0}, "shareholder_risk": {"score": 0.7}}},
    )
    assert merged["signals"]["equity_pledge_ratio_pct"] == 30.0
    assert merged["signals"]["insider_net_sell_intensity"] == 0.7

    _, score, details = compute_fragility_score(merged)
    gate = build_forensics_gate(merged, score, details)
    assert gate["gate_action"] == "VETO"
    assert gate["valuation_haircut_pct"] == 40.0


def test_cli_end_to_end_json(tmp_path: Path):
    sample = forensics_examples_dir() / "sample_input.json"
    res = subprocess.run(
        [sys.executable, "-m", "equity_valuation_risk.forensics.cli", "--input", str(sample), "--output-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[OK]" in res.stdout
    for fn in ("red_flag_graph.json", "fragility_scorecard.json", "90d_monitor_plan.json", "forensics_gate.json"):
        assert (tmp_path / "forensics" / fn).exists()


def test_financial_fetcher_trend_and_trajectory_imports():
    """Regression: assemble_forensics_input(compute_trend=True) with >=5 quarters and compute_historical_trajectory must not fail with unqualified imports."""
    from equity_valuation_risk.forensics.adapters.financial_fetcher import (
        assemble_forensics_input,
        compute_historical_trajectory,
    )

    fs_rows = []
    for idx, dt in enumerate([
        "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31",
        "2026-03-31", "2026-06-30", "2026-09-30",
    ]):
        fs_rows.append({
            "date": dt,
            "revenue": 1000.0 + idx * 50.0,
            "net_income": 120.0 + idx * 5.0,
            "operating_cash_flow": 130.0 + idx * 5.0,
            "cash": 500.0,
            "short_term_debt": 100.0,
            "long_term_debt": 100.0,
            "total_assets": 2000.0,
            "total_liabilities": 800.0,
            "book_value": 1200.0,
            "receivables": 120.0,
            "inventory": 150.0,
            "other_receivables": 20.0,
            "goodwill": 30.0,
        })
    bundle = {
        "symbol": "600519.SH",
        "name": "测试龙头",
        "industry_name": "食品饮料-白酒",
        "provider": "unit_test",
        "fs_rows": fs_rows,
    }
    payload = assemble_forensics_input(bundle, as_of_date="2026-12-14", compute_trend=True)
    assert "trend" in payload
    assert payload["trend"]["fragility_trend"] in {"improving", "stable", "volatile", "deteriorating"}
    # Alias fallback must populate cash_to_short_debt & goodwill_to_equity_pct from short_term_debt / book_value
    assert payload["signals"]["cash_to_short_debt"] == pytest.approx(5.0)
    assert payload["signals"]["goodwill_to_equity_pct"] == pytest.approx(2.5)
    traj = compute_historical_trajectory(bundle)
    assert len(traj) >= 2


def test_v9_forensics_schema_alignment_and_strict_smallcap():
    """Verify forensics-gate schema accepts AIRLINE_LEASE & forensics_scope, English 'St' names are not ST, and strict_smallcap honors watch_score."""
    import json
    from pathlib import Path

    from equity_valuation_risk.forensics.adapters.financial_fetcher import (
        assemble_forensics_input,
    )
    from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
    from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score

    schema_path = (
        Path(__file__).resolve().parents[2]
        / "src/equity_valuation_risk/forensics/contracts/forensics-gate.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert "AIRLINE_LEASE" in schema["properties"]["sector_profile"]["enum"]
    assert "forensics_scope" in schema["properties"]

    # Financial stock emits FINANCIAL_LIMITED and financial_rev_drop_risk
    fin_payload = {
        "symbol": "600036.SH",
        "name": "招商银行",
        "industry_name": "金融-银行-股份制银行",
        "signals": {"net_income_ltm": 150e9, "revenue_growth_yoy_pct": -22.5},
    }
    pts, sc, det = compute_fragility_score(fin_payload)
    gate = build_forensics_gate(fin_payload, sc, det)
    assert gate["forensics_scope"] == "FINANCIAL_LIMITED"
    assert pts["financial_rev_drop_risk"] == pytest.approx(50.0)

    # English name starting with "St" must NOT trigger st_delist_risk_score=90
    eng_bundle = {
        "symbol": "600519.SH",
        "name": "Standard Tech",
        "industry_name": "计算机",
        "provider": "unit_test",
        "fs_rows": [{"date": "2025-12-31", "revenue": 1000.0, "net_income": 100.0, "book_value": 500.0}],
    }
    eng_payload = assemble_forensics_input(eng_bundle, as_of_date="2026-12-14", compute_trend=False)
    assert eng_payload["signals"]["st_delist_risk_score"] == 0.0

    # strict_smallcap uses watch_score (32.0) for cash_debt_paradox_combo VETO
    paradox_payload = {
        "symbol": "300999.SZ",
        "name": "小盘测试",
        "industry_name": "电子",
        "signals": {"interest_yield_spread_pct": 3.0},
    }
    fake_details = {
        "sector_profile": "STANDARD",
        "point_scores": {"cash_debt_paradox_risk": 60.0},
        "combo_triggers": ["cash_debt_paradox_combo"],
        "subscores": {"FQ": 20.0, "BS": 50.0},
        "confidence": 0.9,
        "missing_dimensions": [],
    }
    g_std = build_forensics_gate(paradox_payload, 35.0, fake_details, preset="standard")
    g_strict = build_forensics_gate(paradox_payload, 35.0, fake_details, preset="strict_smallcap")
    assert g_std["gate_action"] == "REDUCE"
    assert g_strict["gate_action"] == "VETO"

