"""v10.6 integration tests for wiring forensics and risk_monitor into deep_research/bridge.py."""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
)
from equity_valuation_risk.deep_research.bridge import (
    ledger_to_forensics_payload,
    run_ledger_risk_monitor,
    run_research_workbench,
)
from equity_valuation_risk.deep_research.qa import run_qa


def _make_healthy_ledger() -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="600519.SH",
        symbol="600519.SH",
        name="贵州茅台",
        as_of="2026-05-01",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-02",
                known_at="2024-04-02",
                revenue=1505e8,
                operating_profit=1030e8,
                net_profit_parent=747e8,
                deducted_net_profit=745e8,
                ocf=665e8,
                capex=55e8,
                monetary_funds=1600e8,
                short_term_debt=10e8,
                long_term_debt=0.0,
                accounts_receivable=5e8,
                inventory=460e8,
                goodwill=0.0,
                total_assets=2720e8,
                total_liabilities=510e8,
                parent_equity=2150e8,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-02",
                known_at="2025-04-02",
                revenue=1741e8,
                operating_profit=1190e8,
                net_profit_parent=862e8,
                deducted_net_profit=860e8,
                ocf=924e8,
                capex=60e8,
                monetary_funds=1850e8,
                short_term_debt=8e8,
                long_term_debt=0.0,
                accounts_receivable=6e8,
                inventory=510e8,
                goodwill=0.0,
                total_assets=2980e8,
                total_liabilities=560e8,
                parent_equity=2330e8,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-02",
                known_at="2026-04-02",
                revenue=1920e8,
                operating_profit=1310e8,
                net_profit_parent=950e8,
                deducted_net_profit=948e8,
                ocf=1010e8,
                capex=62e8,
                monetary_funds=2100e8,
                short_term_debt=6e8,
                long_term_debt=0.0,
                accounts_receivable=6.5e8,
                inventory=540e8,
                goodwill=0.0,
                total_assets=3280e8,
                total_liabilities=600e8,
                parent_equity=2580e8,
            ),
        ],
        governance=GovernanceSnapshot(),
    )


def _make_distressed_ledger() -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="000999.SZ",
        symbol="000999.SZ",
        name="*ST风险测试",
        as_of="2026-05-01",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-20",
                known_at="2024-04-20",
                revenue=12e8,
                operating_profit=-1.5e8,
                net_profit_parent=-1.8e8,
                deducted_net_profit=-2.1e8,
                ocf=-2.5e8,
                capex=1.0e8,
                monetary_funds=3.0e8,
                short_term_debt=12.0e8,
                long_term_debt=8.0e8,
                accounts_receivable=6.0e8,
                inventory=5.0e8,
                other_receivables=3.0e8,
                goodwill=10.0e8,
                total_assets=35.0e8,
                total_liabilities=28.0e8,
                parent_equity=7.0e8,
                interest_expense=1.4e8,
                interest_income=0.02e8,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=10e8,
                operating_profit=-2.8e8,
                net_profit_parent=-3.2e8,
                deducted_net_profit=-3.5e8,
                ocf=-4.0e8,
                capex=0.8e8,
                monetary_funds=2.5e8,
                short_term_debt=15.0e8,
                long_term_debt=9.0e8,
                accounts_receivable=7.5e8,
                inventory=6.0e8,
                other_receivables=4.0e8,
                goodwill=10.0e8,
                total_assets=36.0e8,
                total_liabilities=31.0e8,
                parent_equity=5.0e8,
                interest_expense=1.8e8,
                interest_income=0.01e8,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-20",
                known_at="2026-04-20",
                revenue=2.5e8,
                operating_profit=-4.0e8,
                net_profit_parent=-4.5e8,
                deducted_net_profit=-4.8e8,
                ocf=-3.8e8,
                capex=0.5e8,
                monetary_funds=1.8e8,
                short_term_debt=18.0e8,
                long_term_debt=10.0e8,
                accounts_receivable=8.0e8,
                inventory=6.5e8,
                other_receivables=4.5e8,
                goodwill=10.0e8,
                total_assets=36.0e8,
                total_liabilities=33.0e8,
                parent_equity=3.0e8,
                interest_expense=2.2e8,
                interest_income=0.01e8,
                audit_opinion=AuditOpinionType.QUALIFIED,
            ),
        ],
        governance=GovernanceSnapshot(
            is_st=True,
            pledge_ratio_pct=78.0,
            pledge_near_liquidation_pct=10.0,
            major_holder_reduction_pct=4.5,
            auditor_changed_recently=True,
        ),
    )


def test_healthy_workbench_wires_forensics_risk_monitor_and_memo(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_healthy_600519"
    res = run_research_workbench(
        case_dir=case_dir,
        ledger=_make_healthy_ledger(),
        skip_cpe_in_qa=True,
        render_memo=True,
    )
    assert "risk_monitor" in res["modules"]
    assert "forensics" in res["modules"]
    assert res["modules"]["risk_monitor"]["gate_action"] in {"PASS", "DEGRADED"}
    assert res["modules"]["risk_monitor"]["triggered_count"] == 0
    assert res["modules"]["forensics"]["forensics_gate"]["gate_action"] == "PASS"
    assert (case_dir / "forensics" / "forensics_gate.json").is_file()
    assert (case_dir / "forensics" / "red_flag_graph.json").is_file()
    assert (case_dir / "risk_monitor" / "risk_assessment.json").is_file()

    memo_text = (case_dir / "integrated" / "ic_memo.md").read_text(encoding="utf-8")
    assert "Forensics 财务排雷" in memo_text
    assert "Risk Monitor 交易风控" in memo_text
    assert "### 1.3 Forensics 组合排雷与 Risk Monitor 交易风控" in memo_text


def test_distressed_ledger_triggers_risk_monitor_and_forensics_veto_and_blocks_buy(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_distressed_000999"
    ledger = _make_distressed_ledger()

    # Verify standalone adapters first
    rm = run_ledger_risk_monitor(ledger)
    assert rm["gate_action"] == "VETO"
    assert "ST_001" in rm["triggered_rule_ids"]
    assert "ST_002" in rm["triggered_rule_ids"]
    assert "PLEDGE_001" in rm["triggered_rule_ids"]

    f_payload = ledger_to_forensics_payload(ledger, risk_monitor_payload=rm)
    assert f_payload["signals"]["st_delist_risk_score"] >= 90.0
    assert f_payload["signals"]["equity_pledge_ratio_pct"] == 78.0

    # Run full workbench
    res = run_research_workbench(
        case_dir=case_dir,
        ledger=ledger,
        skip_cpe_in_qa=True,
        render_memo=True,
    )
    assert res["modules"]["risk_monitor"]["gate_action"] == "VETO"
    assert res["modules"]["forensics"]["forensics_gate"]["gate_action"] == "VETO"
    assert res["modules"]["forensics"]["forensics_gate"]["is_blacklisted"] is True

    # Inject conflicting BUY thesis and verify QA hard veto catches both Forensics & Risk Monitor
    (case_dir / "subjective_thesis.json").write_text(
        json.dumps(
            {
                "ic_recommendation": "BUY",
                "moat_strength": "wide",
                "moat_trend": "stable",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    qa = run_qa(case_dir, skip_cpe=True, write_report=True)
    assert qa["qa_verdict"] == "Fail"
    crit_descs = [i["description"] for i in qa["issues"] if i["severity"] == "Critical"]
    assert any("Forensics 排雷门禁为 VETO" in d for d in crit_descs)
    assert any("Risk Monitor 触发 critical 级风控警报" in d for d in crit_descs)


def test_external_risk_monitor_features_trigger_event_rule(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_ext_risk"
    res = run_research_workbench(
        case_dir=case_dir,
        ledger=_make_healthy_ledger(),
        risk_monitor_features={
            "controlling_holder_equity_frozen_ratio": 0.35,
            "legal_dispute_count_12m": 4,
        },
        skip_cpe_in_qa=True,
    )
    rm = res["modules"]["risk_monitor"]
    assert rm["gate_action"] == "VETO"
    assert "SHH_RISK_003" in rm["triggered_rule_ids"]


def test_workbench_can_disable_forensics_and_risk_monitor(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_disabled"
    res = run_research_workbench(
        case_dir=case_dir,
        ledger=_make_healthy_ledger(),
        run_forensics=False,
        run_risk_monitor=False,
        skip_cpe_in_qa=True,
    )
    assert "forensics" not in res["modules"]
    assert "risk_monitor" not in res["modules"]
    assert not (case_dir / "forensics" / "forensics_gate.json").exists()
    assert not (case_dir / "risk_monitor" / "risk_assessment.json").exists()
