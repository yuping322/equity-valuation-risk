"""Tests for M3 Agent Bridge: PIT-guarded QualitativeFactBundle, InvestigationDossier, and MCP tools."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from typing import Any

import pytest

from equity_valuation_risk.agent_bridge import (
    AccountingFootnoteFact,
    EventFact,
    FactValidationError,
    PITViolationError,
    QualitativeFactBundle,
    SourceTier,
    evr_export_fpe_restrictions,
    evr_generate_dossier,
    evr_submit_facts_and_reevaluate,
    generate_investigation_dossier,
    risk_monitor_event_update,
    risk_monitor_scan,
    validate_fact_bundle,
)


def _valid_accounting_fact(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "fact_type": "restricted_cash_controlling_shareholder",
        "amount_cny": 1_250_000_000.0,
        "published_at": "2025-04-28T16:00:00+08:00",
        "known_at": "2025-04-29T09:00:00+08:00",
        "source_tier": SourceTier.OFFICIAL_FILING.value,
        "source_url": "https://www.cninfo.com.cn/new/disclosure/detail?stockCode=000001&announcementId=123456",
        "evidence_quote": "As of period end, RMB 1.25 billion of monetary funds were pledged as bank acceptance deposits.",
    }
    base.update(overrides)
    return base


def _valid_event_fact(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event_type": "csrc_investigation",
        "severity_level": "CRITICAL",
        "published_at": "2025-04-29T18:00:00+08:00",
        "known_at": "2025-04-29T20:00:00+08:00",
        "source_tier": SourceTier.OFFICIAL_FILING.value,
        "source_url": "https://www.szse.cn/disclosure/listed/bulletinDetail/index.html?abc123",
        "evidence_quote": "CSRC issued an investigation notice for overstated revenue in FY2024.",
        "revenue_exposure_pct": 18.5,
        "corroborated_count": 2,
    }
    base.update(overrides)
    return base


def _valid_bundle_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": "qualitative_fact_bundle/1.0",
        "instrument_id": "000001.SZ",
        "decision_at": "2025-05-01T00:00:00Z",
        "accounting_facts": [_valid_accounting_fact()],
        "event_facts": [_valid_event_fact()],
    }
    base.update(overrides)
    return base


def _canonical_ledger_dict() -> dict[str, Any]:
    return {
        "instrument_id": "000001.SZ",
        "symbol": "000001",
        "name": "Sample Industrial Co",
        "market": "CN",
        "as_of": "2025-05-01T00:00:00Z",
        "archetype": "INDUSTRIAL",
        "periods": [
            {
                "report_period": "2024-12-31",
                "published_date": "2025-04-20",
                "known_at": "2025-04-20T00:00:00Z",
                "revenue": 12_000_000_000.0,
                "operating_profit": 1_800_000_000.0,
                "net_profit_parent": 1_400_000_000.0,
                "deducted_net_profit": 1_350_000_000.0,
                "ocf": 1_600_000_000.0,
                "capex": 400_000_000.0,
                "da": 300_000_000.0,
                "monetary_funds": 3_000_000_000.0,
                "cash_and_equivalents_end": 1_800_000_000.0,
                "short_term_debt": 500_000_000.0,
                "long_term_debt": 400_000_000.0,
                "total_assets": 18_000_000_000.0,
                "total_liabilities": 8_000_000_000.0,
                "parent_equity": 10_000_000_000.0,
            }
        ],
        "governance": {
            "inquiry_letters": [
                {
                    "title": "SZSE Inquiry Letter",
                    "linkUrl": "https://www.szse.cn/disclosure/inquiry_001.pdf",
                }
            ]
        },
        "market_data": {
            "as_of": "2025-05-01",
            "price": 15.0,
            "shares_outstanding": 1_000_000_000.0,
            "market_cap": 15_000_000_000.0,
        },
    }


# ---------------------------------------------------------------------------
# 1. Fail-closed PIT & Schema Validation
# ---------------------------------------------------------------------------


def test_validate_fact_bundle_accepts_valid_bundle_and_serializes_plain_dict() -> None:
    raw = _valid_bundle_dict()
    bundle = validate_fact_bundle(raw, decision_at="2025-05-01T00:00:00Z")

    assert isinstance(bundle, QualitativeFactBundle)
    assert bundle.schema_version == "qualitative_fact_bundle/1.0"
    assert bundle.instrument_id == "000001.SZ"
    assert len(bundle.accounting_facts) == 1
    assert isinstance(bundle.accounting_facts[0], AccountingFootnoteFact)
    assert bundle.accounting_facts[0].source_tier is SourceTier.OFFICIAL_FILING
    assert len(bundle.event_facts) == 1
    assert isinstance(bundle.event_facts[0], EventFact)

    plain = bundle.to_dict()
    assert isinstance(plain, dict)
    assert plain["accounting_facts"][0]["source_tier"] == "official_filing"
    assert plain["event_facts"][0]["source_tier"] == "official_filing"
    round_tripped = validate_fact_bundle(bundle, decision_at="2025-05-01T00:00:00Z")
    assert round_tripped.to_dict() == plain


@pytest.mark.parametrize(
    ("known_at", "decision_at"),
    [
        ("2025-05-01T00:00:01Z", "2025-05-01T00:00:00Z"),
        ("2025-05-01T09:00:00+08:00", "2025-05-01T00:30:00Z"),
        ("2025-06-15T12:00:00Z", "2025-05-01T00:00:00Z"),
    ],
)
def test_pit_guard_blocks_future_known_at_accounting_fact(known_at: str, decision_at: str) -> None:
    raw = _valid_bundle_dict(
        decision_at=decision_at,
        accounting_facts=[_valid_accounting_fact(known_at=known_at)],
        event_facts=[],
    )
    with pytest.raises(PITViolationError, match="known_at"):
        validate_fact_bundle(raw, decision_at=decision_at)


def test_pit_guard_blocks_future_known_at_event_fact() -> None:
    raw = _valid_bundle_dict(
        accounting_facts=[],
        event_facts=[
            _valid_event_fact(
                published_at="2025-05-01T01:00:00Z",
                known_at="2025-05-01T02:00:00Z",
            )
        ],
    )
    with pytest.raises(PITViolationError, match="known_at"):
        validate_fact_bundle(raw, decision_at="2025-05-01T00:00:00Z")


def test_pit_guard_blocks_published_after_known_at() -> None:
    raw = _valid_bundle_dict(
        accounting_facts=[
            _valid_accounting_fact(
                published_at="2025-04-30T10:00:00Z",
                known_at="2025-04-29T10:00:00Z",
            )
        ],
        event_facts=[],
    )
    with pytest.raises(PITViolationError, match="published_at"):
        validate_fact_bundle(raw, decision_at="2025-05-01T00:00:00Z")


@pytest.mark.parametrize("bad_quote", ["", "   ", "\n\t"])
def test_rejects_missing_or_blank_evidence_quote(bad_quote: str) -> None:
    raw = _valid_bundle_dict(
        accounting_facts=[_valid_accounting_fact(evidence_quote=bad_quote)],
        event_facts=[],
    )
    with pytest.raises(FactValidationError):
        validate_fact_bundle(raw, decision_at="2025-05-01T00:00:00Z")


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://files.example.com/report.pdf",
        "javascript:alert(1)",
        "/relative/path/report.pdf",
        "https://",
        "https://example.com/has space.pdf",
    ],
)
def test_rejects_invalid_source_url(bad_url: str) -> None:
    raw = _valid_bundle_dict(
        accounting_facts=[],
        event_facts=[_valid_event_fact(source_url=bad_url)],
    )
    with pytest.raises(FactValidationError):
        validate_fact_bundle(raw, decision_at="2025-05-01T00:00:00Z")


def test_rejects_unknown_fields_and_invalid_source_tier() -> None:
    with pytest.raises(FactValidationError):
        validate_fact_bundle(
            _valid_bundle_dict(unexpected_extra_key="nope"),
            decision_at="2025-05-01T00:00:00Z",
        )

    with pytest.raises(FactValidationError):
        validate_fact_bundle(
            _valid_bundle_dict(
                accounting_facts=[_valid_accounting_fact(source_tier="social_media_blog")],
                event_facts=[],
            ),
            decision_at="2025-05-01T00:00:00Z",
        )


# ---------------------------------------------------------------------------
# 2. InvestigationDossier Trigger Generation
# ---------------------------------------------------------------------------


def test_generate_investigation_dossier_detects_all_seven_triggers_and_preserves_urls() -> None:
    inquiry_url = "https://www.sse.com.cn/disclosure/listedinfo/announcement/inquiry_2025_01.pdf"
    reg_url = "https://www.csrc.gov.cn/csrc/c101928/penalty_2025_09.shtml"

    ledger = {
        "instrument_id": "600999.SH",
        "symbol": "600999",
        "as_of": "2025-05-01T00:00:00Z",
        "monetary_funds": 5_000_000_000.0,
        "cash_and_equivalents_end": 2_500_000_000.0,
        "restatement_equity_diff": -320_000_000.0,
        "restatement_net_profit_diff": -180_000_000.0,
        "pledge_ratio_pct": 52.0,
        "pledge_near_liquidation_pct": 18.5,
        "goodwill": 4_200_000_000.0,
        "parent_equity": 10_000_000_000.0,
        "governance": {
            "inquiry_letters": [
                {
                    "title": "SSE 2024 Annual Report Inquiry Letter",
                    "date": "2025-04-20",
                    "linkUrl": inquiry_url,
                }
            ],
            "regulatory_measures": [
                {
                    "title": "CSRC Warning Letter on Revenue Recognition",
                    "date": "2025-04-25",
                    "url": reg_url,
                }
            ],
            "auditor_changed_recently": True,
            "previous_auditor": "BigFour LLP",
            "current_auditor": "SmallAudit CPA",
        },
    }

    dossier = generate_investigation_dossier(ledger, verdict={"gate": "WATCH"})

    assert dossier["schema_version"] == "investigation_dossier/1.0"
    assert dossier["instrument_id"] == "600999.SH"
    assert dossier["symbol"] == "600999"
    assert dossier["as_of"] == "2025-05-01T00:00:00Z"

    triggers_by_code = {t["trigger_code"]: t for t in dossier["quantitative_triggers"]}
    expected_codes = {
        "RESTRICTED_CASH_SPIKE",
        "EXCHANGE_INQUIRY_LETTER",
        "REGULATORY_MEASURE",
        "NEGATIVE_RESTATEMENT",
        "AUDITOR_CHANGE",
        "PLEDGE_LIQUIDATION_RISK",
        "HIGH_GOODWILL_OVERHANG",
    }
    assert set(triggers_by_code.keys()) == expected_codes

    assert inquiry_url in triggers_by_code["EXCHANGE_INQUIRY_LETTER"]["candidate_urls"]
    assert reg_url in triggers_by_code["REGULATORY_MEASURE"]["candidate_urls"]
    for trigger in dossier["quantitative_triggers"]:
        assert trigger["agent_task"]
        assert isinstance(trigger["candidate_urls"], list)
        assert len(trigger["candidate_urls"]) >= 1


def test_generate_investigation_dossier_clean_ledger_has_no_triggers() -> None:
    @dataclass
    class CleanGovernance:
        inquiry_letters: list[dict[str, Any]]
        regulatory_measures: list[dict[str, Any]]
        auditor_changed_recently: bool = False

    @dataclass
    class CleanLedger:
        instrument_id: str
        symbol: str
        as_of: str
        monetary_funds: float
        cash_and_equivalents_end: float
        restatement_equity_diff: float
        restatement_net_profit_diff: float
        pledge_ratio_pct: float
        pledge_near_liquidation_pct: float
        goodwill: float
        parent_equity: float
        governance: CleanGovernance

    clean = CleanLedger(
        instrument_id="600519.SH",
        symbol="600519",
        as_of="2025-05-01T00:00:00Z",
        monetary_funds=100_000_000_000.0,
        cash_and_equivalents_end=99_000_000_000.0,
        restatement_equity_diff=0.0,
        restatement_net_profit_diff=0.0,
        pledge_ratio_pct=0.0,
        pledge_near_liquidation_pct=0.0,
        goodwill=0.0,
        parent_equity=200_000_000_000.0,
        governance=CleanGovernance(inquiry_letters=[], regulatory_measures=[]),
    )
    dossier = generate_investigation_dossier(clean, verdict=None)
    assert dossier["quantitative_triggers"] == []
    assert dossier["instrument_id"] == "600519.SH"


# ---------------------------------------------------------------------------
# 3. End-to-End MCP Tools Workflow (Real core.pipeline + Lazy Mock)
# ---------------------------------------------------------------------------


def test_evr_submit_facts_and_reevaluate_end_to_end_gate_diff() -> None:
    ledger = _canonical_ledger_dict()

    dossier = evr_generate_dossier(ledger)
    trigger_codes = {t["trigger_code"] for t in dossier["quantitative_triggers"]}
    assert "RESTRICTED_CASH_SPIKE" in trigger_codes
    assert "EXCHANGE_INQUIRY_LETTER" in trigger_codes

    fact_bundle = _valid_bundle_dict()
    result = evr_submit_facts_and_reevaluate(ledger, fact_bundle)

    assert result["instrument_id"] == "000001.SZ"
    assert result["quant_only_gate"] in {"PASS", "WATCH"}
    assert result["augmented_gate"] == "VETO"
    assert result["gate_diff"] == {
        "quant_only_gate": result["quant_only_gate"],
        "augmented_gate": "VETO",
        "changed": True,
    }
    assert result["verdict"]["augmented_gate"]["action"] == "VETO"
    assert result["verdict"]["quant_only_gate"]["action"] == result["quant_only_gate"]


def test_evr_submit_facts_and_reevaluate_blocks_pit_leakage_fail_closed() -> None:
    ledger = _canonical_ledger_dict()
    ledger["as_of"] = "2025-04-28T00:00:00Z"

    future_bundle = _valid_bundle_dict(
        decision_at="2025-05-10T00:00:00Z",
        accounting_facts=[_valid_accounting_fact(known_at="2025-04-29T09:00:00+08:00")],
        event_facts=[],
    )
    with pytest.raises(PITViolationError):
        evr_submit_facts_and_reevaluate(ledger, future_bundle)


def test_evr_evaluate_stock_delegates_lazily_to_core_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[dict[str, Any], dict[str, Any] | None]] = []

    def fake_evaluate_ledger(
        ledger_dict: dict[str, Any],
        qualitative_facts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        captured.append((ledger_dict, qualitative_facts))
        return {
            "instrument_id": ledger_dict["instrument_id"],
            "symbol": ledger_dict["symbol"],
            "gate": "VETO" if qualitative_facts else "PASS",
        }

    fake_core = types.ModuleType("equity_valuation_risk.core")
    fake_pipeline = types.ModuleType("equity_valuation_risk.core.pipeline")
    fake_pipeline.evaluate_ledger = fake_evaluate_ledger  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "equity_valuation_risk.core", fake_core)
    monkeypatch.setitem(sys.modules, "equity_valuation_risk.core.pipeline", fake_pipeline)

    ledger = {
        "instrument_id": "000001.SZ",
        "symbol": "000001",
        "as_of": "2025-05-01T00:00:00Z",
    }
    result = evr_submit_facts_and_reevaluate(ledger, _valid_bundle_dict())

    assert len(captured) == 2
    assert isinstance(captured[0][1], dict)
    assert captured[0][1]["schema_version"] == "qualitative_fact_bundle/1.0"
    assert captured[1][1] is None
    assert result["quant_only_gate"] == "PASS"
    assert result["augmented_gate"] == "VETO"
    assert result["gate_diff"]["changed"] is True


def test_evr_export_fpe_restrictions_and_legacy_reexports() -> None:
    restrictions = evr_export_fpe_restrictions(
        [
            {
                "instrument_id": "000001.SZ",
                "symbol": "000001",
                "augmented_gate": {
                    "action": "VETO",
                    "max_weight_cap": 0.0,
                    "veto_reasons": ["CSRC investigation"],
                    "warnings": [],
                    "triggered_rules": ["QUAL_EVENT"],
                },
            },
            {
                "instrument_id": "000002.SZ",
                "symbol": "000002",
                "augmented_gate": {
                    "action": "REDUCE",
                    "max_weight_cap": 0.02,
                    "veto_reasons": [],
                    "warnings": ["Auditor changed recently"],
                    "triggered_rules": ["AUDITOR_CHANGE"],
                },
            },
            {
                "instrument_id": "600519.SH",
                "symbol": "600519",
                "augmented_gate": {
                    "action": "PASS",
                    "max_weight_cap": 1.0,
                    "veto_reasons": [],
                    "warnings": [],
                    "triggered_rules": [],
                },
            },
        ]
    )
    assert restrictions["schema_version"] == "fpe_restrictions/1.0"
    assert restrictions["total_evaluated"] == 3
    assert restrictions["blocked_ids"] == ["000001.SZ"]
    assert restrictions["watchlist_ids"] == ["000002.SZ"]
    assert restrictions["cleared_ids"] == ["600519.SH"]
    assert len(restrictions["restricted_instruments"]) == 2
    assert restrictions["restricted_instruments"][0]["action"] == "BLOCK_BUY"
    assert restrictions["restricted_instruments"][0]["max_weight_cap"] == 0.0
    assert restrictions["restricted_instruments"][1]["action"] == "CAP_WEIGHT"
    assert restrictions["restricted_instruments"][1]["max_weight_cap"] == 0.02

    assert callable(risk_monitor_scan)
    assert callable(risk_monitor_event_update)
