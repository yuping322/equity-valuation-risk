"""End-to-end tests for the closed-loop single-company research archive (`evr research deep`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from equity_valuation_risk.research.event_store import ResearchEventStore
from equity_valuation_risk.research.monitoring import (
    ThesisIndicator,
    ThesisRecord,
    save_thesis_ledger,
)


def _make_ledger(
    *,
    as_of: str = "2026-04-15",
    price: float = 50.0,
    gross_margin_2025: float = 0.40,
    restricted_cash_2025: float = 0.0,
    restatement_np_diff: float = 0.0,
    restatement_eq_diff: float = 0.0,
    restatement_reason: str = "",
) -> dict[str, Any]:
    rev_2024 = 1000.0
    rev_2025 = 1100.0
    gp_2024 = rev_2024 * 0.42
    gp_2025 = rev_2025 * gross_margin_2025
    return {
        "instrument_id": "CN:600309.SH",
        "symbol": "600309.SH",
        "name": "测试制造",
        "market": "CN",
        "industry": "化学原料",
        "as_of": as_of,
        "archetype": "INDUSTRIAL",
        "data_sources": ["offline_test"],
        "periods": [
            {
                "report_period": "2024-12-31",
                "published_date": "2025-04-01",
                "known_at": "2025-04-01",
                "period_type": "FY",
                "revenue": rev_2024,
                "cost_of_revenue": rev_2024 - gp_2024,
                "gross_profit": gp_2024,
                "operating_profit": 200.0,
                "net_profit_parent": 150.0,
                "deducted_net_profit": 148.0,
                "ocf": 180.0,
                "capex": 60.0,
                "da": 40.0,
                "monetary_funds": 300.0,
                "cash_and_equivalents_end": 300.0,
                "short_term_debt": 50.0,
                "noncurrent_liab_1y": 0.0,
                "long_term_debt": 100.0,
                "total_assets": 1500.0,
                "total_liabilities": 500.0,
                "parent_equity": 1000.0,
                "audit_opinion": "STANDARD_UNQUALIFIED",
            },
            {
                "report_period": "2025-12-31",
                "published_date": "2026-04-01",
                "known_at": "2026-04-01",
                "period_type": "FY",
                "revenue": rev_2025,
                "cost_of_revenue": rev_2025 - gp_2025,
                "gross_profit": gp_2025,
                "operating_profit": 220.0,
                "net_profit_parent": 165.0,
                "deducted_net_profit": 162.0,
                "ocf": 195.0,
                "capex": 65.0,
                "da": 42.0,
                "monetary_funds": 350.0,
                "cash_and_equivalents_end": 350.0 - restricted_cash_2025,
                "restricted_cash": restricted_cash_2025,
                "short_term_debt": 40.0,
                "noncurrent_liab_1y": 0.0,
                "long_term_debt": 90.0,
                "total_assets": 1650.0,
                "total_liabilities": 520.0,
                "parent_equity": 1130.0,
                "audit_opinion": "STANDARD_UNQUALIFIED",
                "restatement_net_profit_diff": restatement_np_diff,
                "restatement_equity_diff": restatement_eq_diff,
                "restatement_reason": restatement_reason,
            },
        ],
        "market_data": {
            "as_of": as_of,
            "price": price,
            "shares_outstanding": 100.0,
            "market_cap": price * 100.0,
            "risk_free_rate_10y": 0.025,
        },
        "governance": {
            "pledge_ratio_pct": 0.0,
            "is_st": False,
        },
    }


def _make_assumptions(
    *,
    version: str,
    opex_ratio: float,
    wacc: float,
    capex_y: float = 60.0,
    include_locked: bool = False,
) -> dict[str, Any]:
    base_scenario = {
        "scenario": "base",
        "base_year": 2025,
        "segments": [
            {
                "segment_id": "core",
                "name": "主营产品",
                "base_revenue": 1100.0,
                "base_gross_margin": 0.40,
                "drivers": [
                    {"year": 2026, "volume": 100.0, "asp": 12.0, "unit_cost": 7.0, "capacity": 130.0},
                    {"year": 2027, "volume": 110.0, "asp": 12.2, "unit_cost": 7.1, "capacity": 140.0},
                    {"year": 2028, "volume": 120.0, "asp": 12.4, "unit_cost": 7.2, "capacity": 150.0},
                ],
            }
        ],
        "opex_ratio_by_year": {"2026": opex_ratio, "2027": opex_ratio, "2028": opex_ratio},
        "tax_rate": 0.25,
        "da_ratio_of_revenue": 0.04,
        "total_capex_by_year": {"2026": capex_y, "2027": capex_y, "2028": capex_y},
        "nwc_ratio_of_revenue": 0.12,
        "base_nwc": 132.0,
        "base_net_debt": -220.0,
        "diluted_shares": 100.0,
        "wacc": wacc,
        "terminal_growth": 0.02,
        "assumptions": [
            {
                "assumption_id": f"opex_{version}",
                "metric": "opex_ratio",
                "scope": "consolidated",
                "period": "2026-2028",
                "scenario": "base",
                "value": opex_ratio,
                "unit": "ratio",
                "source_type": "researcher_confirmed",
                "rationale": "基于产线规模效应",
                "author": "analyst",
                "is_confirmed": True,
                "version": 1 if version == "v1" else 2,
            }
        ],
    }
    bear_scenario = json.loads(json.dumps(base_scenario))
    bear_scenario["scenario"] = "bear"
    bear_scenario["segments"][0]["drivers"][0]["volume"] = 85.0
    doc: dict[str, Any] = {
        "version": version,
        "scenarios": [bear_scenario, base_scenario],
        "run_default_stress": True,
    }
    if include_locked:
        doc["locked_forecasts"] = [
            {
                "report_period": "2025-12-31",
                "metric": "revenue",
                "pre_guidance_forecast": 1000.0,
                "pre_official_forecast": 1080.0,
            }
        ]
    return doc


def _run_deep(
    case_dir: Path,
    ledger_path: Path,
    *,
    as_of: str,
) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "equity_valuation_risk.cli",
            "research",
            "deep",
            "600309.SH",
            "--case",
            str(case_dir),
            "--ledger",
            str(ledger_path),
            "--as-of",
            as_of,
            "--no-risk-monitor",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def test_deep_research_two_period_closed_loop_with_attribution_and_thesis(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_600309"
    inputs_dir = case_dir / "inputs"
    inputs_dir.mkdir(parents=True)

    # Seed thesis ledger so deep run automatically evaluates real PIT periods & persists
    thesis = ThesisRecord(
        thesis_id="THESIS_600309",
        instrument_id="CN:600309.SH",
        claim="毛利率保持 35% 以上",
        owner="analyst",
        expires_at="2027-12-31",
        indicators=(
            ThesisIndicator(
                indicator_id="GM_FLOOR",
                metric="gross_margin",
                period_basis="FY",
                operator=">=",
                threshold=0.35,
                consecutive_periods_required=2,
                is_hard_falsifier=True,
            ),
        ),
    )
    save_thesis_ledger(case_dir, thesis)

    # Verified qualitative facts (e.g., restricted cash override)
    (inputs_dir / "qualitative_facts.json").write_text(
        json.dumps(
            {
                "verified_restricted_cash": {
                    "amount": 50.0,
                    "source": "2025年报附注",
                    "known_at": "2026-04-01",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Round 1: initial official archive
    led1_path = tmp_path / "ledger_v1.json"
    led1_path.write_text(json.dumps(_make_ledger(as_of="2026-04-15"), ensure_ascii=False), encoding="utf-8")
    (inputs_dir / "assumptions.json").write_text(
        json.dumps(_make_assumptions(version="v1", opex_ratio=0.14, wacc=0.09, include_locked=True), ensure_ascii=False),
        encoding="utf-8",
    )
    out1 = _run_deep(case_dir, led1_path, as_of="2026-04-15")
    assert out1["snapshot_id"]
    assert out1["previous_snapshot_id"] is None
    assert out1["has_qualitative_facts"] is True
    assert out1["has_assumptions"] is True
    assert out1["has_valuation_attribution"] is False
    assert out1["thesis_state"] == "ON_TRACK"

    # Round 2: updated assumptions + price -> triggers valuation attribution & stress tests
    led2_path = tmp_path / "ledger_v2.json"
    led2_path.write_text(
        json.dumps(
            _make_ledger(
                as_of="2026-05-01",
                price=55.0,
                restatement_np_diff=-12.5,
                restatement_eq_diff=-10.0,
                restatement_reason="prior_period_adjustment",
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inputs_dir / "assumptions.json").write_text(
        json.dumps(
            _make_assumptions(version="v2", opex_ratio=0.16, wacc=0.10, capex_y=75.0, include_locked=True),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out2 = _run_deep(case_dir, led2_path, as_of="2026-05-01")
    assert out2["snapshot_id"] != out1["snapshot_id"]
    assert out2["previous_snapshot_id"] == out1["snapshot_id"]
    assert out2["has_valuation_attribution"] is True

    store = ResearchEventStore(case_dir / "archive")
    snap2 = store.load_snapshot_payload(out2["snapshot_id"])
    assert snap2 is not None
    # Forecast, stress_tests, valuation_attribution, thesis_monitoring all present
    mods = snap2["modules"]
    assert mods["forecast"]["status"] == "ok"
    assert mods["stress_tests"]["metrics"]["outcomes"]
    attr = mods["valuation_attribution"]["metrics"]
    assert attr["reconciled"] is True
    assert abs(attr["unexplained_residual"]) <= 1e-4
    assert mods["thesis_monitoring"]["metrics"]["evaluations"][0]["outcome"] == "pass"

    # Restatement diff recorded on new snapshot without mutating old snapshot
    snap1 = store.load_snapshot_payload(out1["snapshot_id"])
    assert snap1 is not None
    assert "restatement_diff" not in snap1["changes"]
    assert snap2["changes"]["restatement_diff"]["affected_periods"][0]["net_profit_diff"] == -12.5

    # One-page summary renders attribution, stress, forecast comparison & restatement
    summary_md = (case_dir / "integrated" / "one_page_summary.md").read_text(encoding="utf-8")
    assert "估值变化归因" in summary_md
    assert "情景 DCF 区间" in summary_md
    assert "压力测试" in summary_md
    assert "财报更正/重述影响" in summary_md
    assert "预告前预测 1,000.00" in summary_md
