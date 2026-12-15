"""Tests for core.pipeline and unified CLI subcommands (M2)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from equity_valuation_risk import cli
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.pipeline import (
    evaluate_batch,
    evaluate_ledger,
    evaluate_with_provider,
)
from equity_valuation_risk.core.verdict import FundamentalVerdict, GateAction


def _make_healthy_ledger(
    symbol: str = "600519",
    instrument_id: str = "600519.SH",
    name: str = "Sample Liquor Co",
    as_of: str = "2025-05-15",
) -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id=instrument_id,
        symbol=symbol,
        name=name,
        market="CN",
        as_of=as_of,
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-03",
                known_at="2024-04-03",
                revenue=1400.0,
                operating_profit=950.0,
                net_profit_parent=700.0,
                deducted_net_profit=695.0,
                ocf=740.0,
                capex=60.0,
                da=35.0,
                monetary_funds=1500.0,
                cash_and_equivalents_end=1480.0,
                interest_income=35.0,
                interest_expense=2.0,
                short_term_debt=10.0,
                long_term_debt=0.0,
                accounts_receivable=20.0,
                inventory=400.0,
                goodwill=0.0,
                total_assets=2500.0,
                total_liabilities=400.0,
                parent_equity=2050.0,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-03",
                known_at="2025-04-03",
                revenue=1600.0,
                operating_profit=1100.0,
                net_profit_parent=800.0,
                deducted_net_profit=795.0,
                ocf=850.0,
                capex=65.0,
                da=40.0,
                monetary_funds=1700.0,
                cash_and_equivalents_end=1680.0,
                interest_income=42.0,
                interest_expense=2.0,
                short_term_debt=10.0,
                long_term_debt=0.0,
                accounts_receivable=22.0,
                inventory=430.0,
                goodwill=0.0,
                total_assets=2800.0,
                total_liabilities=420.0,
                parent_equity=2320.0,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            ),
        ],
        governance=GovernanceSnapshot(
            pledge_ratio_pct=0.0,
            is_st=False,
        ),
        market_data=MarketSnapshot(
            as_of=as_of,
            price=100.0,
            shares_outstanding=100.0,
            market_cap=10000.0,
            float_market_cap=10000.0,
            pe_ttm=12.5,
            pb=4.3,
            risk_free_rate_10y=0.022,
            sw_l3_industry="白酒",
        ),
        data_sources=["fixture_test"],
    )


def test_pipeline_zero_pollution_imports() -> None:
    """core/pipeline.py must only import stdlib and equity_valuation_risk.core.*."""
    pipeline_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "equity_valuation_risk"
        / "core"
        / "pipeline.py"
    )
    tree = ast.parse(pipeline_path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "matplotlib",
        "mcp",
        "requests",
        "akshare",
        "presentation",
        "agent_bridge",
        "providers",
        "exporters",
        "benchmarks",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_roots
                if root == "equity_valuation_risk":
                    assert alias.name.startswith("equity_valuation_risk.core.")
        elif isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            assert parts[0] not in forbidden_roots
            if parts[0] == "equity_valuation_risk":
                assert len(parts) >= 2 and parts[1] == "core", (
                    f"Forbidden non-core import in core/pipeline.py: {node.module}"
                )


def test_evaluate_ledger_accepts_object_and_dict_and_is_deterministic() -> None:
    ledger = _make_healthy_ledger()
    verdict_from_obj = evaluate_ledger(ledger)
    verdict_from_dict = evaluate_ledger(ledger.to_dict())

    assert isinstance(verdict_from_obj, FundamentalVerdict)
    assert verdict_from_obj.symbol == "600519"
    assert verdict_from_obj.instrument_id == "600519.SH"
    assert verdict_from_obj.as_of == "2025-05-15"
    assert verdict_from_obj.decision_at == "2025-05-15"
    assert verdict_from_obj.quant_only_gate.action == GateAction.PASS
    assert verdict_from_obj.augmented_gate.action == GateAction.PASS
    assert verdict_from_obj.normalized.clean_nopat > 0
    assert verdict_from_obj.expectations.clean_epv_per_share is not None

    # Data lineage verification
    lineage = verdict_from_obj.data_lineage
    assert lineage["as_of"] == "2025-05-15"
    assert lineage["decision_at"] == "2025-05-15"
    assert lineage["data_sources"] == ["fixture_test"]
    assert lineage["period_count"] == 2
    assert lineage["latest_report_period"] == "2024-12-31"
    assert lineage["has_qualitative_facts"] is False

    # Deterministic hash repeatability
    assert verdict_from_obj.deterministic_hash
    assert verdict_from_obj.deterministic_hash == verdict_from_obj.compute_hash()
    assert verdict_from_obj.deterministic_hash == verdict_from_dict.deterministic_hash
    assert verdict_from_obj.to_dict() == verdict_from_dict.to_dict()


def test_dual_track_quant_only_vs_augmented_gate() -> None:
    ledger = _make_healthy_ledger()
    severe_facts = {
        "event_facts": [
            {
                "fact_type": "csrc_investigation",
                "source_tier": "official_filing",
                "severity": "critical",
                "known_at": "2025-05-10",
                "summary": "CSRC filed formal investigation notice",
            }
        ]
    }
    verdict = evaluate_ledger(ledger, qualitative_facts=severe_facts)

    assert verdict.quant_only_gate.action == GateAction.PASS
    assert verdict.augmented_gate.action == GateAction.VETO
    assert verdict.augmented_gate.max_weight_cap == 0.0
    assert verdict.data_lineage["has_qualitative_facts"] is True
    # Expectations engine receives augmented_gate (VETO -> VALUE_TRAP)
    assert verdict.expectations.regime_label == "VALUE_TRAP"


def test_evaluate_batch_and_with_provider() -> None:
    l1 = _make_healthy_ledger(symbol="600519", instrument_id="600519.SH", name="Co A")
    l2 = _make_healthy_ledger(symbol="000858", instrument_id="000858.SZ", name="Co B")

    facts_by_symbol = {
        "000858": {
            "event_facts": [
                {
                    "fact_type": "csrc_investigation",
                    "source_tier": "official_filing",
                    "severity": "critical",
                    "known_at": "2025-05-10",
                    "summary": "Investigation notice",
                }
            ]
        }
    }

    verdicts = evaluate_batch([l1, l2.to_dict()], facts_by_symbol=facts_by_symbol)
    assert len(verdicts) == 2
    assert verdicts[0].symbol == "600519"
    assert verdicts[0].augmented_gate.action == GateAction.PASS
    assert verdicts[1].symbol == "000858"
    assert verdicts[1].quant_only_gate.action == GateAction.PASS
    assert verdicts[1].augmented_gate.action == GateAction.VETO

    class _FakeProvider:
        def fetch_ledger(self, symbol: str, as_of: str) -> CanonicalFinancialLedger:
            return _make_healthy_ledger(
                symbol=symbol,
                instrument_id=f"{symbol}.SH",
                name="Co A",
                as_of=as_of,
            )

    verdict_prov = evaluate_with_provider("600519", "2025-05-15", _FakeProvider())
    assert verdict_prov.symbol == "600519"
    assert verdict_prov.as_of == "2025-05-15"
    assert verdict_prov.deterministic_hash == verdicts[0].deterministic_hash


def test_cli_evaluate_gate_dossier_and_export_fpe(tmp_path: Path) -> None:
    ledger = _make_healthy_ledger()
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps(ledger.to_dict(), ensure_ascii=False), encoding="utf-8")

    facts_path = tmp_path / "facts.json"
    facts_payload = {
        "event_facts": [
            {
                "fact_type": "csrc_investigation",
                "source_tier": "official_filing",
                "severity": "critical",
                "known_at": "2025-05-10",
                "summary": "Formal regulatory filing",
            }
        ]
    }
    facts_path.write_text(json.dumps(facts_payload, ensure_ascii=False), encoding="utf-8")

    # 1. evr evaluate (with --facts, --out, --markdown)
    verdict_path = tmp_path / "verdict.json"
    md_path = tmp_path / "report.md"
    rc = cli.main(
        [
            "evaluate",
            "--input",
            str(ledger_path),
            "--facts",
            str(facts_path),
            "--out",
            str(verdict_path),
            "--markdown",
            str(md_path),
        ]
    )
    assert rc == 0
    assert verdict_path.exists()
    assert md_path.exists()

    verdict_json = json.loads(verdict_path.read_text(encoding="utf-8"))
    assert verdict_json["symbol"] == "600519"
    assert verdict_json["quant_only_gate"]["action"] == "PASS"
    assert verdict_json["augmented_gate"]["action"] == "VETO"
    assert verdict_json["deterministic_hash"]
    assert "600519" in md_path.read_text(encoding="utf-8")

    # 2. evr gate
    gate_path = tmp_path / "gate.json"
    rc = cli.main(
        [
            "gate",
            "--input",
            str(ledger_path),
            "--facts",
            str(facts_path),
            "--out",
            str(gate_path),
        ]
    )
    assert rc == 0
    gate_json = json.loads(gate_path.read_text(encoding="utf-8"))
    assert gate_json["quant_only_gate"]["action"] == "PASS"
    assert gate_json["augmented_gate"]["action"] == "VETO"

    # 3. evr dossier
    dossier_path = tmp_path / "dossier.json"
    rc = cli.main(
        [
            "dossier",
            "--input",
            str(ledger_path),
            "--out",
            str(dossier_path),
        ]
    )
    assert rc == 0
    dossier_json = json.loads(dossier_path.read_text(encoding="utf-8"))
    assert dossier_json["schema_version"] == "investigation_dossier/1.0"
    assert dossier_json["symbol"] == "600519"

    # 4. evr export-fpe (single verdict JSON)
    fpe_path = tmp_path / "fpe.json"
    rc = cli.main(
        [
            "export-fpe",
            "--input",
            str(verdict_path),
            "--out",
            str(fpe_path),
        ]
    )
    assert rc == 0
    fpe_json = json.loads(fpe_path.read_text(encoding="utf-8"))
    assert fpe_json["schema_version"] == "fpe_trading_restrictions/1.0"
    assert len(fpe_json["restrictions"]) == 1
    assert fpe_json["restrictions"][0]["instrument_id"] == "600519.SH"
    assert fpe_json["restrictions"][0]["verdict_hash"] == verdict_json["deterministic_hash"]

    # 5. evr export-fpe (list of verdicts JSON)
    verdicts_list_path = tmp_path / "verdicts.json"
    verdicts_list_path.write_text(json.dumps([verdict_json], ensure_ascii=False), encoding="utf-8")
    fpe_list_path = tmp_path / "fpe_list.json"
    rc = cli.main(
        [
            "export-fpe",
            "--input",
            str(verdicts_list_path),
            "--out",
            str(fpe_list_path),
        ]
    )
    assert rc == 0
    fpe_list_json = json.loads(fpe_list_path.read_text(encoding="utf-8"))
    assert fpe_list_json["deterministic_hash"] == fpe_json["deterministic_hash"]


def test_cli_help_and_legacy_backward_compat(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    for cmd in ("evaluate", "gate", "dossier", "export-fpe", "benchmark", "valuation", "risk", "forensics"):
        assert cmd in out

    assert cli.main(["risk", "--help"]) == 0
    assert cli.main(["--version"]) == 0
    assert cli.main(["nonexistent-cmd"]) == 2
