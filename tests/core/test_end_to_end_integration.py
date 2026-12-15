"""End-to-end integration and regression tests across providers, core, agent_bridge, presentation, exporters, risk_monitor, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk import __version__
from equity_valuation_risk.agent_bridge import (
    AccountingFootnoteFact,
    EventFact,
    QualitativeFactBundle,
    SourceTier,
    evr_submit_facts_and_reevaluate,
    generate_investigation_dossier,
    validate_fact_bundle,
)
from equity_valuation_risk.cli import main as cli_main
from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
from equity_valuation_risk.core.expectations.engine import evaluate_expectations
from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.normalizer.engine import normalize_ledger
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.verdict import GateAction
from equity_valuation_risk.exporters.fpe_restrictions import (
    export_fpe_trading_restrictions,
)
from equity_valuation_risk.presentation.charts import (
    plot_accounting_bridge,
    plot_expectations_margin,
)
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown
from equity_valuation_risk.providers.lixinger_provider import LixingerProvider
from equity_valuation_risk.risk_monitor.data.feature_builder import (
    FeatureBuilder,
    SecurityFeatureBundle,
)
from equity_valuation_risk.risk_monitor.engine.security_normalizer import (
    normalize_security,
)


def _sample_ledger_with_tz_known_at() -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="Test Industrial Co",
        market="CN",
        as_of="2024-04-29",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2022-12-31",
                published_date="2023-04-28",
                known_at="2023-05-01T09:30:00+08:00",
                revenue=1000.0,
                operating_profit=220.0,
                net_profit_parent=165.0,
                deducted_net_profit=160.0,
                ocf=190.0,
                capex=50.0,
                da=40.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=420.0,
                interest_income=10.0,
                short_term_debt=40.0,
                long_term_debt=60.0,
                accounts_receivable=80.0,
                inventory=100.0,
                goodwill=20.0,
                total_assets=1500.0,
                total_liabilities=400.0,
                parent_equity=1100.0,
            ),
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-26",
                known_at="2024-04-29T09:30:00+08:00",
                revenue=1200.0,
                operating_profit=280.0,
                net_profit_parent=210.0,
                deducted_net_profit=205.0,
                ocf=240.0,
                capex=55.0,
                da=45.0,
                monetary_funds=600.0,
                cash_and_equivalents_end=350.0,
                interest_income=4.0,
                short_term_debt=320.0,
                long_term_debt=80.0,
                accounts_receivable=100.0,
                inventory=130.0,
                goodwill=30.0,
                total_assets=1800.0,
                total_liabilities=600.0,
                parent_equity=1200.0,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-28",
                known_at="2025-04-29T09:30:00+08:00",
                revenue=1400.0,
                operating_profit=300.0,
                net_profit_parent=225.0,
                deducted_net_profit=220.0,
                ocf=250.0,
                capex=60.0,
                da=50.0,
                monetary_funds=700.0,
                cash_and_equivalents_end=680.0,
                interest_income=14.0,
                short_term_debt=50.0,
                long_term_debt=50.0,
                accounts_receivable=900.0,  # huge future AR spike that must NOT leak to 2024-04-29
                inventory=900.0,  # huge future inventory spike that must NOT leak
                goodwill=30.0,
                total_assets=2400.0,
                total_liabilities=700.0,
                parent_equity=1700.0,
            ),
        ],
        governance=GovernanceSnapshot(),
        market_data=MarketSnapshot(
            as_of="2024-04-29",
            price=20.0,
            shares_outstanding=100.0,
            market_cap=2000.0,
            pe_ttm=10.0,
            pb=1.7,
            risk_free_rate_10y=0.022,
            sw_l3_industry="白酒",
        ),
        data_sources=["unit_test"],
    )


def test_pit_same_day_timestamp_and_cross_timezone_enforcement() -> None:
    ledger = _sample_ledger_with_tz_known_at()

    # Same-day morning timestamp (2024-04-29T09:30:00+08:00) MUST be visible on date-only as_of="2024-04-29"
    periods = ledger.pit_periods("2024-04-29")
    assert [p.report_period for p in periods] == ["2022-12-31", "2023-12-31"]

    # Before market open (09:00+08:00) MUST exclude 09:30+08:00
    periods_pre_open = ledger.pit_periods("2024-04-29T09:00:00+08:00")
    assert [p.report_period for p in periods_pre_open] == ["2022-12-31"]

    # Cross-timezone PIT violation: 01:30Z == 09:30+08:00 > 09:00+08:00 (01:00Z)
    future_fact = {
        "event_facts": [
            {
                "event_type": "csrc_investigation",
                "severity_level": "critical",
                "source_tier": "official_filing",
                "known_at": "2024-04-29T01:30:00Z",
                "evidence_quote": "CSRC filing investigation notice",
            }
        ]
    }
    with pytest.raises(ValueError, match="PIT violation"):
        evaluate_gate(ledger, qualitative_facts=future_fact, decision_at="2024-04-29T09:00:00+08:00")


def test_agent_bridge_fact_bundle_seam_into_core_gate_and_normalizer() -> None:
    ledger = _sample_ledger_with_tz_known_at()
    bundle = QualitativeFactBundle(
        instrument_id="CN:600519",
        decision_at="2024-04-29",
        accounting_facts=[
            AccountingFootnoteFact(
                fact_type="restricted_cash",
                amount_cny=400.0,
                published_at="2024-04-28T18:00:00+08:00",
                known_at="2024-04-29T09:30:00+08:00",
                source_tier=SourceTier.OFFICIAL_FILING,
                source_url="https://www.cninfo.com.cn/new/disclosure/detail?id=1",
                evidence_quote="Note 5.1: 400.0 pledged deposit for controlling shareholder.",
            )
        ],
        event_facts=[
            EventFact(
                event_type="csrc_investigation",
                severity_level="critical",
                published_at="2024-04-28T19:00:00+08:00",
                known_at="2024-04-29T09:30:00+08:00",
                source_tier=SourceTier.OFFICIAL_FILING,
                source_url="https://www.cninfo.com.cn/new/disclosure/detail?id=2",
                evidence_quote="CSRC issued formal investigation notice for suspected disclosure violations.",
            )
        ],
    )
    validated = validate_fact_bundle(bundle, decision_at="2024-04-29")
    verdict = evaluate_ledger(ledger, qualitative_facts=validated.to_dict(), decision_at="2024-04-29")

    # Official AccountingFootnoteFact.amount_cny=400 MUST override heuristic cash penalty (600 - 400 = 200)
    assert verdict.normalized.clean_unrestricted_cash == pytest.approx(200.0)
    cash_adj = next(a for a in verdict.normalized.adjustments if a.slot == "cash_restriction")
    assert cash_adj.overridden_heuristic is True
    assert cash_adj.source == "official_filing"
    assert cash_adj.adjustment_amount == pytest.approx(-400.0)

    # Official EventFact(event_type="csrc_investigation", severity_level="critical") MUST trigger VETO
    assert verdict.augmented_gate.action == GateAction.VETO
    assert verdict.augmented_gate.max_weight_cap == 0.0
    assert any("CSRC issued formal investigation" in r for r in verdict.augmented_gate.veto_reasons)


def test_stage3_expectations_respects_decision_at_without_future_leak() -> None:
    ledger = _sample_ledger_with_tz_known_at()
    # Set ledger.as_of in the future (2025-05-01), but evaluate at earlier decision_at="2024-04-29"
    ledger.as_of = "2025-05-01"
    norm = normalize_ledger(ledger, decision_at="2024-04-29")
    _, gate = evaluate_gate(ledger, decision_at="2024-04-29")

    exp_at_2024 = evaluate_expectations(ledger, norm, gate, decision_at="2024-04-29")
    # At 2024-04-29, latest AR is 100 (15% haircut = 15.0), NOT 2024-12-31's 900 (haircut 135.0)
    assert exp_at_2024.clean_asset_floor_per_share is not None
    assert any("15% AR (15.00)" in n for n in exp_at_2024.notes)


def test_fundamental_verdict_to_fpe_exporter_markdown_and_charts(tmp_path: Path) -> None:
    ledger = _sample_ledger_with_tz_known_at()
    bundle = validate_fact_bundle(
        {
            "instrument_id": "CN:600519",
            "decision_at": "2024-04-29",
            "accounting_facts": [],
            "event_facts": [
                {
                    "event_type": "csrc_investigation",
                    "severity_level": "critical",
                    "published_at": "2024-04-28T18:00:00+08:00",
                    "known_at": "2024-04-29T09:30:00+08:00",
                    "source_tier": "official_filing",
                    "source_url": "https://www.cninfo.com.cn/new/disclosure/detail?id=99",
                    "evidence_quote": "Formal CSRC investigation.",
                }
            ],
        },
        decision_at="2024-04-29",
    )
    verdict = evaluate_ledger(ledger, qualitative_facts=bundle.to_dict(), decision_at="2024-04-29")

    # 1. FPE exporter MUST properly unpack nested GateResult & blacklist VETOed stocks
    fpe = export_fpe_trading_restrictions([verdict])
    assert fpe["blacklist"] == ["CN:600519"]
    assert fpe["max_weight_caps"]["CN:600519"] == 0.0
    row = fpe["restrictions"][0]
    assert row["gate_action"] == "VETO"
    assert row["is_blacklisted"] is True
    assert len(row["veto_reasons"]) >= 1

    # 2. Markdown renderer MUST render clean gate actions, real audit rows, and real floor numbers
    md = render_verdict_markdown(verdict)
    assert "`VETO`" in md
    assert "{'action':" not in md
    assert "Clean Unrestricted Cash" in md
    assert "No forensic accounting adjustments recorded" not in md
    assert "| **Clean Asset Floor** | N/A |" not in md
    assert "| **Clean EPV Floor** | N/A |" not in md
    assert "| **EPV WACC Band** | N/A |" not in md

    # 3. Charts MUST render cleanly from a real FundamentalVerdict
    bridge_png = plot_accounting_bridge(verdict, tmp_path / "bridge.png")
    margin_png = plot_expectations_margin(verdict, tmp_path / "margin.png")
    assert bridge_png.exists() and bridge_png.stat().st_size > 1000
    assert margin_png.exists() and margin_png.stat().st_size > 1000


def test_lixinger_provider_to_pipeline_and_dossier_roundtrip() -> None:
    def mock_query(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if endpoint == "cn/company":
            return {"code": 1, "data": [{"stockCode": "600519", "name": "Mock Liquor", "fsType": "non_financial"}]}
        if endpoint == "cn/company/industries":
            return {"code": 1, "data": [{"source": "sw_2021", "level": "three", "name": "白酒", "stockCode": "801125"}]}
        if endpoint.startswith("cn/company/fs/"):
            return {
                "code": 1,
                "data": [
                    {
                        "date": "2023-12-31",
                        "reportDate": "2024-04-26",
                        "q": {
                            "ps": {
                                "oi": {"t": 1500.0},
                                "op": {"t": 600.0},
                                "np": {"t": 450.0},
                                "npatoshopc": {"t": 440.0},
                                "npatoshopc_nrgal": {"t": 435.0},
                                "fe_ii": {"t": 20.0},
                                "fe_ie": {"t": 2.0},
                            },
                            "bs": {
                                "c_and_ce": {"t": 800.0},
                                "st_b": {"t": 10.0},
                                "ta": {"t": 2500.0},
                                "tl": {"t": 400.0},
                                "teatoshopc": {"t": 2000.0},
                                "ar": {"t": 30.0},
                                "inv": {"t": 400.0},
                                "gw": {"t": 0.0},
                            },
                            "cfs": {
                                "ncffoa": {"t": 500.0},
                                "c_and_ce_at_eop": {"t": 780.0},
                                "cpfa_ia_and_ol_ta": {"t": 80.0},
                                "da": {"t": 60.0},
                            },
                        },
                    }
                ],
            }
        if endpoint.startswith("cn/company/fundamental/"):
            return {"code": 1, "data": [{"date": "2024-04-29", "mc": 5000.0, "fmc": 5000.0, "pe_ttm": 11.4, "pb": 2.5, "sp": 50.0}]}
        if endpoint == "cn/company/candlestick":
            return {"code": 1, "data": [{"date": "2024-04-29", "close": 50.0, "amount": 100.0}]}
        if endpoint == "macro/national-debt":
            return {"code": 1, "data": [{"date": "2024-04-29", "tcm_y10": 2.3}]}
        return {"code": 1, "data": []}

    provider = LixingerProvider(query_fn=mock_query)
    ledger_dict = provider.fetch_ledger("600519", "2024-04-29")
    verdict = evaluate_ledger(ledger_dict, decision_at="2024-04-29")
    assert verdict.quant_only_gate.action == GateAction.PASS
    assert verdict.data_lineage["period_count"] == 1
    assert verdict.expectations.clean_epv_per_share is not None
    assert verdict.expectations.clean_epv_per_share > 0

    dossier = generate_investigation_dossier(ledger_dict, verdict)
    assert dossier["schema_version"] == "investigation_dossier/1.0"

    res = evr_submit_facts_and_reevaluate(
        ledger_dict,
        {
            "instrument_id": "CN:600519",
            "decision_at": "2024-04-29",
            "accounting_facts": [],
            "event_facts": [],
        },
    )
    assert res["quant_only_gate"] == "PASS"
    assert res["augmented_gate"] == "PASS"


def test_risk_monitor_feature_builder_extracts_real_lixinger_q_fields() -> None:
    fb = FeatureBuilder(lixinger=None, akshare=None)
    sec = normalize_security("600519")
    bundle = SecurityFeatureBundle(security=sec, as_of_date="2024-05-01")

    fs_rows = [
        {
            "date": "2022-12-31",
            "q": {
                "bs": {"gw": {"t": 100.0}, "teatoshopc": {"t": 500.0}},
                "ps": {
                    "npatoshopc": {"t": -50.0},
                    "npatoshopc_nrgal": {"t": -60.0},
                    "oi": {"t": 80_000_000.0},
                },
                "cfs": {"ncffoa": {"t": -20.0}},
            },
        },
        {
            "date": "2023-12-31",
            "q": {
                "bs": {"gw": {"t": 200.0}, "teatoshopc": {"t": 400.0}},
                "ps": {
                    "npatoshopc": {"t": -80.0},
                    "npatoshopc_nrgal": {"t": -90.0},
                    "oi": {"t": 50_000_000.0},
                },
                "cfs": {"ncffoa": {"t": -40.0}},
            },
        },
    ]
    fb._populate_financial_features(bundle, fs_rows)

    assert bundle.features["goodwill_to_equity"].value == pytest.approx(0.5)
    assert bundle.features["net_assets_negative"].value is False
    assert bundle.features["net_profit_negative_years"].value == 2
    assert bundle.features["operating_revenue_below_threshold"].value is True
    assert bundle.features["cashflow_to_netprofit_ttm"].value == pytest.approx(-0.5)
    assert bundle.features["profit_growth_yoy"].value == pytest.approx(-0.6)


def test_base_rate_short_alias_does_not_false_match_substrings() -> None:
    table = BaseRateTable()
    assert table.resolve_distribution("capital goods").sector_key == "default"
    assert table.resolve_distribution("credit services").sector_key == "default"
    assert table.resolve_distribution("hospitality").sector_key == "default"
    assert table.resolve_distribution("IT services").sector_key == "tech_semiconductor"
    assert table.resolve_distribution("IT").sector_key == "tech_semiconductor"


def test_cli_version_and_benchmark_out_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert __version__ == "1.0.0"
    assert cli_main(["--version"]) == 0
    assert "1.0.0" in capsys.readouterr().out

    out_file = tmp_path / "bench.json"
    out_file.write_text('{"stale": true}\n', encoding="utf-8")
    assert cli_main(["benchmark", "--out", str(out_file)]) == 0
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert "stale" not in data
    assert data["case_counts"]["total"] == 20
