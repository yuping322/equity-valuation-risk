"""Unit and integration tests for equity_valuation_risk.deep_research (Phase 1 + Phase 2)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from equity_valuation_risk.cli import main as evr_main
from equity_valuation_risk.common.paths import (
    deep_research_contracts_dir,
    deep_research_examples_dir,
    deep_research_rules_dir,
    default_research_dir,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.deep_research import (
    ResearchCase,
    init_case,
    ledger_to_fqe_facts,
    load_manifest,
    run_fqe,
    run_qa,
    run_research_workbench,
    scaffold_cpe,
    seed_cpe_from_ledgers,
)


def _build_sample_ledger(
    *,
    symbol: str = "600519.SH",
    name: str = "贵州茅台",
    as_of: str = "2026-04-12",
    revenue_scale: float = 1.0,
    margin_scale: float = 1.0,
    is_st: bool = False,
) -> CanonicalFinancialLedger:
    periods = []
    for idx, year in enumerate((2021, 2022, 2023, 2024, 2025)):
        rev = (100_000.0 + idx * 15_000.0) * revenue_scale
        op = rev * 0.55 * margin_scale
        ni = rev * 0.45 * margin_scale
        ocf = ni * 1.05
        periods.append(
            FinancialPeriod(
                report_period=f"{year}-12-31",
                published_date=f"{year + 1}-03-31",
                known_at=f"{year + 1}-03-31",
                revenue=rev,
                operating_profit=op,
                net_profit_parent=ni,
                deducted_net_profit=ni * 0.98,
                ocf=ocf,
                capex=rev * 0.05,
                da=rev * 0.03,
                monetary_funds=rev * 0.70,
                cash_and_equivalents_end=rev * 0.68,
                interest_income=rev * 0.015,
                interest_expense=0.0,
                short_term_debt=0.0,
                noncurrent_liab_1y=0.0,
                long_term_debt=0.0,
                accounts_receivable=rev * 0.03,
                inventory=rev * 0.25,
                goodwill=0.0,
                total_assets=rev * 2.4,
                total_liabilities=rev * 0.45,
                parent_equity=rev * 1.85,
                total_rd=rev * 0.04,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            )
        )
    return CanonicalFinancialLedger(
        instrument_id=symbol,
        symbol=symbol,
        name=name,
        as_of=as_of,
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=periods,
        governance=GovernanceSnapshot(is_st=is_st),
        market_data=MarketSnapshot(as_of=as_of, price=1500.0, shares_outstanding=1256.0, market_cap=2_000_000.0 * revenue_scale),
        data_sources=["lixinger_test_fixture"],
    )


def test_packaged_resources_and_env_override(monkeypatch: Any, tmp_path: Path) -> None:
    assert (deep_research_rules_dir() / "fqe_mvp_rules.json").is_file()
    assert (deep_research_contracts_dir() / "fqe-output-contract.json").is_file()
    assert (deep_research_contracts_dir() / "cpe-output-contract.json").is_file()
    assert (deep_research_examples_dir() / "sample_financial_facts.json").is_file()
    assert (deep_research_examples_dir() / "catl_300750" / "verdict.json").is_file()

    monkeypatch.setenv("EVR_RESEARCH_DIR", str(tmp_path / "custom_cases"))
    assert default_research_dir() == tmp_path / "custom_cases"


def test_fqe_standalone_and_qa_pass(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20260324_600519"
    sample_input = deep_research_examples_dir() / "sample_financial_facts.json"

    res = run_fqe(input_path=sample_input, case_dir=case_dir)
    verdict = res["verdict"]
    assert verdict["schema_version"] == "0.3.0"
    assert verdict["rules_version"] == "0.3.0"
    assert verdict["verdict"]["grade"] in {"A", "B", "C", "D"}

    case = ResearchCase(case_dir)
    assert case.financial_facts_path.is_file()
    assert case.evidence_path.is_file()
    assert case.fq_adjustments_path.is_file()
    assert case.fq_red_flags_path.is_file()
    assert case.fq_verdict_path.is_file()
    assert not case.competitive_positioning_dir.exists()

    qa_report = run_qa(case_dir)
    assert qa_report["severity_counts"]["Critical"] == 0, qa_report["issues"]
    assert qa_report["qa_verdict"] in {"Pass", "Pass with Issues"}
    manifest = load_manifest(case_dir)
    assert manifest["modules"]["fqe"]["status"] == "completed"
    assert manifest["modules"]["qa"]["status"] == "completed"


def test_fqe_plus_catl_cpe_example_qa_repaired(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20251231_300750"
    sample_payload = json.loads(
        (deep_research_examples_dir() / "sample_financial_facts.json").read_text(encoding="utf-8")
    )
    sample_payload["company"] = "宁德时代"
    sample_payload["ticker"] = "300750"
    sample_payload["as_of_date"] = "2025-12-31"
    run_fqe(payload=sample_payload, case_dir=case_dir)

    cpe_dst = case_dir / "competitive_positioning"
    shutil.copytree(deep_research_examples_dir() / "catl_300750", cpe_dst)

    qa_report = run_qa(case_dir)
    assert qa_report["severity_counts"]["Critical"] == 0, qa_report["issues"]
    assert qa_report["qa_verdict"] in {"Pass", "Pass with Issues"}
    assert qa_report["constraint_coverage"]["evaluated"] > 0


def test_ledger_to_fqe_facts_pit_filtering() -> None:
    ledger = _build_sample_ledger(as_of="2025-05-01")
    facts = ledger_to_fqe_facts(ledger, decision_at="2025-05-01")
    assert facts["ticker"] == "600519"
    assert facts["company"] == "贵州茅台"
    # 2025-12-31 period has known_at=2026-03-31 > 2025-05-01, so must be PIT-excluded
    period_labels = [p["period"] for p in facts["periods"]]
    assert "2025-12-31" not in period_labels
    assert period_labels == ["2021-12-31", "2022-12-31", "2023-12-31", "2024-12-31"]


def test_cpe_scaffold_and_seed_preserves_manual_claims(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_20260412_600519"
    init_case("600519", company_name="贵州茅台", as_of_date="2026-04-12", case_dir=case_dir)
    scaffold_cpe(case_dir, ticker="600519", company_name="贵州茅台", as_of_date="2026-04-12")

    # Add a researcher-authored manual claim
    claims_path = ResearchCase(case_dir).cpe_claims_path
    claims_doc = json.loads(claims_path.read_text(encoding="utf-8"))
    claims_doc["claims"].append(
        {
            "id": "manual_brand_001",
            "dimension": "brand",
            "claim": "茅台高端白酒品牌定价权显著领先同行",
            "direction": "advantage",
            "severity": "high",
            "supporting_evidence": [],
            "counter_evidence": [],
            "confidence": 0.85,
            "status": "tentative",
        }
    )
    claims_path.write_text(json.dumps(claims_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    subject = _build_sample_ledger(symbol="600519.SH", name="贵州茅台", revenue_scale=1.5, margin_scale=1.2)
    peer1 = _build_sample_ledger(symbol="000858.SZ", name="五粮液", revenue_scale=0.9, margin_scale=0.9)
    peer2 = _build_sample_ledger(symbol="000568.SZ", name="泸州老窖", revenue_scale=0.4, margin_scale=0.95)

    seeded = seed_cpe_from_ledgers(case_dir, subject, [peer1, peer2], as_of_date="2026-04-12")
    assert len(seeded["seeded_claims"]) == 4

    merged = json.loads(claims_path.read_text(encoding="utf-8"))
    ids = [c["id"] for c in merged["claims"]]
    assert "manual_brand_001" in ids
    assert "seed_quant_scale_revenue" in ids
    assert "seed_quant_cost_op_margin" in ids


def test_unified_workbench_and_evr_cross_qa_checks(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_unified_600519"
    subject = _build_sample_ledger(symbol="600519.SH", name="贵州茅台", as_of="2026-04-12")
    peer = _build_sample_ledger(symbol="000858.SZ", name="五粮液", as_of="2026-04-12", revenue_scale=0.6)

    result = run_research_workbench(
        case_dir=case_dir,
        ledger=subject,
        peer_ledgers=[peer],
        run_evr_core=True,
        run_fqe_engine=True,
        run_qa_audit=True,
    )
    assert set(result["modules"].keys()) == {"evr_core", "risk_monitor", "forensics", "fqe", "cpe", "qa"}
    assert ResearchCase(case_dir).evr_verdict_path.is_file()
    assert ResearchCase(case_dir).evr_dossier_path.is_file()
    assert result["modules"]["qa"]["severity_counts"]["Critical"] == 0

    # Inject a simulated EVR VETO verdict + CPE premium conflict and verify QA catches it
    cpe_v_path = ResearchCase(case_dir).cpe_verdict_path
    cpe_v = json.loads(cpe_v_path.read_text(encoding="utf-8"))
    cpe_v["premium_discount_view"]["direction"] = "premium"
    cpe_v_path.write_text(json.dumps(cpe_v, ensure_ascii=False, indent=2), encoding="utf-8")

    fake_veto = {
        "symbol": "600519.SH",
        "augmented_gate": {"action": "VETO"},
    }
    qa_conflict = run_qa(case_dir, evr_verdict=fake_veto, write_report=False)
    descriptions = [i["description"] for i in qa_conflict["issues"]]
    assert any("VETO" in d and "premium" in d for d in descriptions)

    # Ticker mismatch between EVR verdict and case should trigger Critical
    qa_mismatch = run_qa(
        case_dir,
        evr_verdict={"symbol": "300750.SZ", "augmented_gate": {"action": "PASS"}},
        write_report=False,
    )
    assert qa_mismatch["qa_verdict"] == "Fail"
    assert qa_mismatch["severity_counts"]["Critical"] >= 1


def test_evr_research_cli_end_to_end(tmp_path: Path) -> None:
    ledger = _build_sample_ledger(symbol="600519.SH", name="贵州茅台", as_of="2026-04-12")
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps(ledger.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    case_dir = tmp_path / "cli_case"
    rc = evr_main(
        [
            "research",
            "run",
            "--ledger",
            str(ledger_path),
            "--case",
            str(case_dir),
            "--no-evr",
        ]
    )
    assert rc == 0
    assert not ResearchCase(case_dir).evr_verdict_path.exists()
    assert ResearchCase(case_dir).fq_verdict_path.is_file()
    assert ResearchCase(case_dir).qa_report_path.is_file()


def test_render_ic_memo_and_cli_memo(tmp_path: Path) -> None:
    from equity_valuation_risk.presentation import render_case_memo

    case_dir = tmp_path / "case_memo_300750"
    subject = _build_sample_ledger(symbol="300750.SZ", name="宁德时代", as_of="2025-12-31")
    run_research_workbench(
        case_dir=case_dir,
        ledger=subject,
        run_evr_core=True,
        run_fqe_engine=True,
        run_qa_audit=False,
    )
    shutil.copytree(deep_research_examples_dir() / "catl_300750", case_dir / "competitive_positioning")
    run_qa(case_dir, write_report=True)

    memo_text = render_case_memo(case_dir)
    assert "# 基本面研究工作底稿（Model Draft）：宁德时代（300750" in memo_text
    assert "## 一、EVR 量化底座与排雷门禁" in memo_text
    assert "## 二、财务质量与盈利规范化（FQE）" in memo_text
    assert "## 三、竞争格局与护城河论证（CPE）" in memo_text
    assert "## 四、研究质量审计与关键不确定性（QA）" in memo_text
    assert "claim_scale_001" in memo_text
    assert ResearchCase(case_dir).ic_memo_path.is_file()

    custom_out = tmp_path / "custom_memo.md"
    rc = evr_main(["research", "memo", "--case", str(case_dir), "--out", str(custom_out)])
    assert rc == 0
    assert custom_out.is_file()
    assert load_manifest(case_dir)["modules"]["memo"]["status"] == "completed"


def test_mcp_deep_research_tools_end_to_end(tmp_path: Path) -> None:
    from equity_valuation_risk.agent_bridge import (
        evr_init_research_case,
        evr_render_research_memo,
        evr_run_fqe,
        evr_run_research_qa,
        evr_run_research_workbench,
    )

    case_dir = str(tmp_path / "mcp_case_600519")
    init_res = evr_init_research_case(
        "600519",
        company_name="贵州茅台",
        as_of_date="2026-04-12",
        case_dir=case_dir,
        with_cpe_scaffold=True,
    )
    assert Path(init_res["manifest_path"]).is_file()
    assert Path(init_res["cpe_paths"]["verdict"]).is_file()

    subject = _build_sample_ledger(symbol="600519.SH", name="贵州茅台", as_of="2026-04-12")
    peer = _build_sample_ledger(symbol="000858.SZ", name="五粮液", as_of="2026-04-12", revenue_scale=0.6)

    fqe_verdict = evr_run_fqe(ledger_dict=subject.to_dict(), case_dir=case_dir, as_of_date="2026-04-12")
    assert fqe_verdict["verdict"]["grade"] in {"A", "B", "C", "D"}

    wb = evr_run_research_workbench(
        case_dir=case_dir,
        ledger_dict=subject.to_dict(),
        peer_ledgers=[peer.to_dict()],
        run_evr_core=True,
        run_fqe_engine=True,
        run_qa_audit=True,
        render_memo=True,
    )
    assert set(wb["modules"].keys()) == {"evr_core", "risk_monitor", "forensics", "fqe", "cpe", "qa", "memo"}

    qa_res = evr_run_research_qa(case_dir)
    assert qa_res["severity_counts"]["Critical"] == 0

    memo_res = evr_render_research_memo(case_dir)
    assert memo_res["char_count"] > 200
    assert Path(memo_res["ic_memo_path"]).is_file()


def test_ledger_to_fqe_facts_annual_only_filters_interim_periods() -> None:
    ledger = _build_sample_ledger(as_of="2026-12-14")
    # Inject interim quarterly periods (Q1/H1/Q3) mixed with annual 12-31 periods
    ledger.periods.append(
        FinancialPeriod(
            report_period="2026-06-30",
            published_date="2026-08-20",
            known_at="2026-08-20",
            revenue=80_000.0,
            operating_profit=40_000.0,
            net_profit_parent=32_000.0,
            ocf=30_000.0,
            capex=2_000.0,
            monetary_funds=60_000.0,
            accounts_receivable=2_500.0,
            inventory=20_000.0,
            parent_equity=200_000.0,
            total_assets=280_000.0,
        )
    )
    ledger.periods.append(
        FinancialPeriod(
            report_period="2026-09-30",
            published_date="2026-10-28",
            known_at="2026-10-28",
            revenue=120_000.0,
            operating_profit=60_000.0,
            net_profit_parent=48_000.0,
            ocf=45_000.0,
            capex=3_000.0,
            monetary_funds=65_000.0,
            accounts_receivable=3_000.0,
            inventory=22_000.0,
            parent_equity=215_000.0,
            total_assets=300_000.0,
        )
    )

    facts_annual = ledger_to_fqe_facts(ledger, decision_at="2026-12-14", annual_only=True)
    assert all(item["period"].endswith("-12-31") for item in facts_annual["periods"])
    assert len(facts_annual["periods"]) == 5

    facts_all = ledger_to_fqe_facts(ledger, decision_at="2026-12-14", annual_only=False)
    assert len(facts_all["periods"]) == 7
    assert facts_all["periods"][-1]["period"] == "2026-09-30"


def test_migrated_sample_fqe_outputs_are_valid_json() -> None:
    sample_out_dir = deep_research_examples_dir() / "sample_fqe_outputs"
    for name in ("adjustments.json", "red_flags.json", "verdict.json"):
        path = sample_out_dir / name
        assert path.is_file(), f"Missing migrated golden FQE output: {name}"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(payload, dict)


def test_batch_runner_script_universe_loading(tmp_path: Path) -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "run_deep_research_batch.py"
    spec = importlib.util.spec_from_file_location("run_deep_research_batch", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    txt = tmp_path / "symbols.txt"
    txt.write_text("# comment\n600519,贵州茅台\n000858.SZ,五粮液\n600519\n", encoding="utf-8")
    loaded = mod.load_universe_from_file(txt)
    assert [x["symbol"] for x in loaded] == ["600519.SH", "000858.SZ"]
    assert loaded[0]["name"] == "贵州茅台"

    args = mod.build_parser().parse_args(["--source", "file", "--symbols-file", str(txt), "--count", "10"])
    assert args.count == 10
    assert args.source == "file"
