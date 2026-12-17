"""End-to-end integration tests for EVR v3.1 workbench, QA hard gates, and CLI commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.deep_research.bridge import run_research_workbench
from equity_valuation_risk.deep_research.case import ResearchCase
from equity_valuation_risk.deep_research.cli import main as research_cli_main
from equity_valuation_risk.deep_research.qa import run_qa


def _build_v3_sample_ledger(
    symbol: str = "600519.SH", name: str = "贵州茅台"
) -> CanonicalFinancialLedger:
    periods: list[FinancialPeriod] = []
    for idx, yr in enumerate(range(2020, 2025)):
        rev = 100_000.0 + idx * 15_000.0
        op = rev * 0.55
        ni = rev * 0.45
        ocf = ni * 1.05
        periods.append(
            FinancialPeriod(
                report_period=f"{yr}-12-31",
                published_date=f"{yr + 1}-03-31",
                known_at=f"{yr + 1}-03-31",
                revenue=rev,
                gross_profit=rev * 0.91,
                operating_profit=op,
                net_profit_parent=ni,
                deducted_net_profit=ni * 0.98,
                ocf=ocf,
                capex=rev * 0.05,
                da=rev * 0.03,
                monetary_funds=rev * 0.70,
                total_assets=rev * 2.20,
                total_liabilities=rev * 0.40,
                parent_equity=rev * 1.80,
                accounts_receivable=rev * 0.02,
                inventory=rev * 0.35,
                short_term_debt=0.0,
                long_term_debt=0.0,
            )
        )
    return CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol=symbol,
        name=name,
        market="CN",
        as_of="2026-04-12",
        periods=periods,
    )


def test_v3_workbench_generates_all_artifacts(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_v3_600519"
    ledger = _build_v3_sample_ledger()
    res = run_research_workbench(
        case_dir=case_dir,
        ledger=ledger,
        run_evr_core=True,
        run_fqe_engine=True,
        run_qa_audit=True,
        skip_cpe_in_qa=True,
        run_v3_forensics=True,
        run_valuation_routing=True,
        init_red_team_scaffold=True,
        variant_perception_input={
            "priced_in_assumptions": {"implied_growth": "6%"},
            "variant_view": {"core_thesis": "Channel mix shift sustains 10%+ FCF CAGR"},
            "catalysts": [
                {
                    "title": "FY2026 dividend payout raise",
                    "expected_window_months": 9,
                    "observable_indicator": "Annual report payout ratio >= 75%",
                    "status": "pending",
                }
            ],
        },
    )

    assert "v3_forensics" in res["modules"]
    assert "valuation_routing" in res["modules"]
    assert "red_team" in res["modules"]
    assert "variant_perception" in res["modules"]

    case = ResearchCase(case_dir)
    for path in (
        case.fq_quarterly_drift_path,
        case.fq_qoe_bridge_path,
        case.fq_market_forensics_path,
        case.kill_switch_path,
        case.valuation_route_path,
        case.cyclical_norm_path,
        case.red_team_memo_path,
        case.variant_perception_path,
    ):
        assert path.is_file(), f"Missing expected v3.1 artifact: {path}"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)


def test_qa_v3_hard_gates_trigger_on_violations(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_v3_qa_fail"
    ledger = _build_v3_sample_ledger()
    run_research_workbench(
        case_dir=case_dir,
        ledger=ledger,
        run_evr_core=True,
        run_fqe_engine=True,
        run_qa_audit=False,
        run_v3_forensics=True,
        run_valuation_routing=True,
        init_red_team_scaffold=True,
        variant_perception_input={
            "priced_in_assumptions": {"implied_growth": "6%"},
            "variant_view": {"core_thesis": "Cheap multiple"},
            "catalysts": [],
        },
    )
    case = ResearchCase(case_dir)

    (case.integrated_dir / "verdict.json").write_text(
        json.dumps({"rating": "BUY", "cliff_override_applied": False}, indent=2),
        encoding="utf-8",
    )
    case.raw_valuation_dir.mkdir(parents=True, exist_ok=True)
    (case.raw_valuation_dir / "summary.json").write_text(
        json.dumps({"upside_pct": -0.692}, indent=2),
        encoding="utf-8",
    )
    case.cyclical_norm_path.write_text(
        json.dumps({"forward_cliff": {"cliff_detected": True}}, indent=2),
        encoding="utf-8",
    )
    case.valuation_route_path.write_text(
        json.dumps({"primary_model": "DCF"}, indent=2),
        encoding="utf-8",
    )
    case.ic_memo_path.write_text(
        "# IC Memo\n估值模型 (P/B-ROE) 显示合理价值为 123.4567890123 元。\n",
        encoding="utf-8",
    )

    qa_report = run_qa(case_dir, skip_cpe=True, write_report=True)
    assert qa_report["qa_verdict"] == "Fail"
    descriptions = "\n".join(item["description"] for item in qa_report["issues"])
    for rule_id in (
        "DR_V3_VALUATION_RATING_INVERSION",
        "DR_V3_RED_TEAM_UNREBUTTED",
        "DR_V3_NO_CATALYST_VALUE_TRAP",
        "DR_V3_CLIFF_OVERRIDE_REQUIRED",
        "DR_V3_MODEL_LABEL_MISMATCH",
        "DR_V3_FORMAT_PRECISION_AND_PCT",
    ):
        assert rule_id in descriptions, f"Expected QA rule {rule_id} to trigger"


def test_cli_v3_subcommands_smoke(tmp_path: Path, capsys: Any) -> None:
    ledger = _build_v3_sample_ledger()
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps(ledger.to_dict(), ensure_ascii=False), encoding="utf-8")
    case_dir = tmp_path / "cli_case"

    rc = research_cli_main(["fqe-deep", "--ledger", str(ledger_path), "--case", str(case_dir)])
    assert rc == 0
    out_fqe = json.loads(capsys.readouterr().out)
    assert out_fqe["symbol"] == "600519.SH"
    assert out_fqe["kill_switch_action"] in {"PASS", "WATCH", "REDUCE", "VETO"}

    rc = research_cli_main(
        ["red-team", "--case", str(case_dir), "--ticker", "600519.SH", "--name", "贵州茅台"]
    )
    assert rc == 0
    out_rt = json.loads(capsys.readouterr().out)
    assert Path(out_rt["memo_path"]).is_file()

    rc = research_cli_main(["benchmark-global", "--strict"])
    assert rc == 0
    out_bench = json.loads(capsys.readouterr().out)
    assert out_bench["counts"]["total"] == 60
    assert out_bench["landmark_white_veto_count"] == 0
