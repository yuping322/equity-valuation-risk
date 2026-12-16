"""Unit tests for T1/T2/T3 evidence tier permission gating in facts_schema."""

from __future__ import annotations

import pytest

from equity_valuation_risk.agent_bridge.facts_schema import (
    EvidenceAction,
    FactValidationError,
    SourceTier,
    classify_evidence_tier_permissions,
    validate_evidence_tier_for_action,
    validate_fact_bundle,
)


def test_evidence_tier_permission_matrix() -> None:
    t1 = classify_evidence_tier_permissions(SourceTier.OFFICIAL_FILING)
    assert t1["accounting_adjustment"] is True
    assert t1["competitive_assumption"] is True
    assert t1["investigation_trigger"] is True

    t2 = classify_evidence_tier_permissions(SourceTier.INDUSTRY_AUTHORITY)
    assert t2["accounting_adjustment"] is False
    assert t2["competitive_assumption"] is True
    assert t2["investigation_trigger"] is True

    t3 = classify_evidence_tier_permissions(SourceTier.TIER1_FINANCIAL_MEDIA)
    assert t3["accounting_adjustment"] is False
    assert t3["competitive_assumption"] is False
    assert t3["investigation_trigger"] is True


def test_validate_evidence_tier_for_action_gates() -> None:
    validate_evidence_tier_for_action(SourceTier.OFFICIAL_FILING, EvidenceAction.ACCOUNTING_ADJUSTMENT)
    validate_evidence_tier_for_action(SourceTier.INDUSTRY_AUTHORITY, EvidenceAction.COMPETITIVE_ASSUMPTION)
    validate_evidence_tier_for_action(SourceTier.TIER1_FINANCIAL_MEDIA, EvidenceAction.INVESTIGATION_TRIGGER)

    with pytest.raises(FactValidationError):
        validate_evidence_tier_for_action(SourceTier.INDUSTRY_AUTHORITY, EvidenceAction.ACCOUNTING_ADJUSTMENT)

    with pytest.raises(FactValidationError):
        validate_evidence_tier_for_action(SourceTier.TIER1_FINANCIAL_MEDIA, EvidenceAction.ACCOUNTING_ADJUSTMENT)


def test_validate_fact_bundle_strict_accounting_tier_and_t2_event() -> None:
    raw = {
        "instrument_id": "300750.SZ",
        "decision_at": "2026-05-01T00:00:00Z",
        "accounting_facts": [
            {
                "fact_type": "restricted_cash",
                "amount_cny": 1000000.0,
                "published_at": "2026-04-20T00:00:00Z",
                "known_at": "2026-04-20T01:00:00Z",
                "source_tier": "tier1_financial_media",
                "source_url": "https://example.com/news/1",
                "evidence_quote": "Media rumor on restricted cash",
            }
        ],
        "event_facts": [
            {
                "event_type": "industry_capacity_data",
                "severity_level": "medium",
                "published_at": "2026-04-21T00:00:00Z",
                "known_at": "2026-04-21T01:00:00Z",
                "source_tier": "industry_authority",
                "source_url": "https://example.com/assoc/stats",
                "evidence_quote": "Industry association Q1 shipment stats",
            }
        ],
    }
    with pytest.raises(FactValidationError, match="not permitted"):
        validate_fact_bundle(raw, "2026-05-01T00:00:00Z", strict_accounting_tier=True)

    # Upgrading accounting fact to OFFICIAL_FILING passes while T2 event remains valid
    raw["accounting_facts"][0]["source_tier"] = "official_filing"
    bundle = validate_fact_bundle(raw, "2026-05-01T00:00:00Z", strict_accounting_tier=True)
    assert bundle.event_facts[0].source_tier is SourceTier.INDUSTRY_AUTHORITY
