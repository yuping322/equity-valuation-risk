"""Fail-closed schema and strict Point-In-Time (PIT) validation for qualitative facts."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError
from equity_valuation_risk.common.numerics import safe_int

SCHEMA_VERSION = "qualitative_fact_bundle/1.0"


class SourceTier(str, Enum):
    """Evidence reliability tier for qualitative facts.

    - T1: OFFICIAL_FILING (exchange filings, audited reports, official inquiry replies)
    - T2: INDUSTRY_AUTHORITY (industry associations, customs, national statistics)
    - T3: TIER1_FINANCIAL_MEDIA / UNVERIFIED_RUMOR (investigation triggers only)
    """

    OFFICIAL_FILING = "official_filing"
    INDUSTRY_AUTHORITY = "industry_authority"
    TIER1_FINANCIAL_MEDIA = "tier1_financial_media"
    UNVERIFIED_RUMOR = "unverified_rumor"


class EvidenceAction(str, Enum):
    """Downstream research action gated by evidence reliability tier."""

    ACCOUNTING_ADJUSTMENT = "accounting_adjustment"
    COMPETITIVE_ASSUMPTION = "competitive_assumption"
    INVESTIGATION_TRIGGER = "investigation_trigger"


class FactValidationError(ValueError):
    """Raised when a qualitative fact bundle fails schema or evidence validation."""


class PITViolationError(FactValidationError):
    """Raised when a fact violates strict Point-In-Time (PIT) causal ordering."""


_TIER_PERMISSIONS: dict[SourceTier, dict[EvidenceAction, bool]] = {
    SourceTier.OFFICIAL_FILING: {
        EvidenceAction.ACCOUNTING_ADJUSTMENT: True,
        EvidenceAction.COMPETITIVE_ASSUMPTION: True,
        EvidenceAction.INVESTIGATION_TRIGGER: True,
    },
    SourceTier.INDUSTRY_AUTHORITY: {
        EvidenceAction.ACCOUNTING_ADJUSTMENT: False,
        EvidenceAction.COMPETITIVE_ASSUMPTION: True,
        EvidenceAction.INVESTIGATION_TRIGGER: True,
    },
    SourceTier.TIER1_FINANCIAL_MEDIA: {
        EvidenceAction.ACCOUNTING_ADJUSTMENT: False,
        EvidenceAction.COMPETITIVE_ASSUMPTION: False,
        EvidenceAction.INVESTIGATION_TRIGGER: True,
    },
    SourceTier.UNVERIFIED_RUMOR: {
        EvidenceAction.ACCOUNTING_ADJUSTMENT: False,
        EvidenceAction.COMPETITIVE_ASSUMPTION: False,
        EvidenceAction.INVESTIGATION_TRIGGER: True,
    },
}


def classify_evidence_tier_permissions(source_tier: SourceTier | str) -> dict[str, bool]:
    """Return allowed downstream actions for a given SourceTier."""
    tier = SourceTier(source_tier)
    perms = _TIER_PERMISSIONS[tier]
    return {action.value: allowed for action, allowed in perms.items()}


def validate_evidence_tier_for_action(
    source_tier: SourceTier | str,
    action: EvidenceAction | str,
) -> None:
    """Enforce evidence tier gate (T1-only accounting adjustments, T2 industry, T3 investigation-only)."""
    tier = SourceTier(source_tier)
    resolved_action = EvidenceAction(action)
    if not _TIER_PERMISSIONS[tier][resolved_action]:
        raise FactValidationError(
            f"Source tier '{tier.value}' is not permitted for action '{resolved_action.value}'."
        )


@dataclass(frozen=True)
class AccountingFootnoteFact:
    """Structured quantitative fact extracted from an accounting footnote or filing."""

    fact_type: str
    amount_cny: float
    published_at: str
    known_at: str
    source_tier: SourceTier
    source_url: str
    evidence_quote: str
    evidence_id: str = ""
    locator: str = ""
    content_hash: str = ""
    period_end: str = ""
    unit: str = "CNY"
    already_provisioned_amount: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict safe for passing into core/ without agent_bridge imports."""
        data = asdict(self)
        data["source_tier"] = self.source_tier.value
        return data


@dataclass(frozen=True)
class EventFact:
    """Structured qualitative event fact extracted from filings or financial media."""

    event_type: str
    severity_level: str
    published_at: str
    known_at: str
    source_tier: SourceTier
    source_url: str
    evidence_quote: str
    revenue_exposure_pct: float | None = None
    corroborated_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict safe for passing into core/ without agent_bridge imports."""
        data = asdict(self)
        data["source_tier"] = self.source_tier.value
        return data


@dataclass(frozen=True)
class QualitativeFactBundle:
    """Validated bundle of accounting footnote and event facts anchored to decision_at."""

    instrument_id: str
    decision_at: str
    accounting_facts: list[AccountingFootnoteFact] = field(default_factory=list)
    event_facts: list[EventFact] = field(default_factory=list)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict safe for passing into core/ without agent_bridge imports."""
        return {
            "schema_version": self.schema_version,
            "instrument_id": self.instrument_id,
            "decision_at": self.decision_at,
            "accounting_facts": [fact.to_dict() for fact in self.accounting_facts],
            "event_facts": [fact.to_dict() for fact in self.event_facts],
        }


_SOURCE_TIER_VALUES = [tier.value for tier in SourceTier]

QUALITATIVE_FACT_BUNDLE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "instrument_id",
        "decision_at",
        "accounting_facts",
        "event_facts",
    ],
    "properties": {
        "schema_version": {"type": "string", "const": SCHEMA_VERSION},
        "instrument_id": {"type": "string", "minLength": 1},
        "decision_at": {"type": "string", "minLength": 1},
        "accounting_facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "fact_type",
                    "amount_cny",
                    "published_at",
                    "known_at",
                    "source_tier",
                    "source_url",
                    "evidence_quote",
                ],
                "properties": {
                    "fact_type": {"type": "string", "minLength": 1},
                    "amount_cny": {"type": "number"},
                    "published_at": {"type": "string", "minLength": 1},
                    "known_at": {"type": "string", "minLength": 1},
                    "source_tier": {"type": "string", "enum": _SOURCE_TIER_VALUES},
                    "source_url": {"type": "string", "minLength": 1},
                    "evidence_quote": {"type": "string", "minLength": 1},
                    "evidence_id": {"type": "string"},
                    "locator": {"type": "string"},
                    "content_hash": {"type": "string"},
                    "period_end": {"type": "string"},
                    "unit": {"type": "string"},
                    "already_provisioned_amount": {"type": "number", "minimum": 0.0},
                },
            },
        },
        "event_facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "event_type",
                    "severity_level",
                    "published_at",
                    "known_at",
                    "source_tier",
                    "source_url",
                    "evidence_quote",
                ],
                "properties": {
                    "event_type": {"type": "string", "minLength": 1},
                    "severity_level": {"type": "string", "minLength": 1},
                    "published_at": {"type": "string", "minLength": 1},
                    "known_at": {"type": "string", "minLength": 1},
                    "source_tier": {"type": "string", "enum": _SOURCE_TIER_VALUES},
                    "source_url": {"type": "string", "minLength": 1},
                    "evidence_quote": {"type": "string", "minLength": 1},
                    "revenue_exposure_pct": {
                        "type": ["number", "null"],
                        "minimum": 0.0,
                        "maximum": 100.0,
                    },
                    "corroborated_count": {"type": "integer", "minimum": 1},
                },
            },
        },
    },
}

_BUNDLE_VALIDATOR = Draft202012Validator(QUALITATIVE_FACT_BUNDLE_SCHEMA)


def _parse_iso_timestamp(
    value: str,
    field_name: str,
    *,
    end_of_day_if_date_only: bool = False,
) -> datetime:
    """Parse an ISO-8601 timestamp string and normalize to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise FactValidationError(f"Invalid or empty ISO-8601 timestamp for '{field_name}'.")
    text = value.strip()
    is_date_only = len(text) == 10 and text[4] == "-" and text[7] == "-"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FactValidationError(
            f"Malformed ISO-8601 timestamp for '{field_name}': {value!r}"
        ) from exc
    if is_date_only and end_of_day_if_date_only:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt


def _validate_http_url(url: str, context: str) -> str:
    """Validate that source_url is a well-formed http(s):// URL."""
    if not isinstance(url, str):
        raise FactValidationError(f"{context}: source_url must be a string.")
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise FactValidationError(f"{context}: invalid source_url {url!r}.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise FactValidationError(
            f"{context}: source_url must be a valid http(s):// URL, got {url!r}."
        )
    return cleaned


def _validate_non_empty_text(value: str, field_name: str, context: str) -> str:
    """Ensure required string fields are non-empty after trimming whitespace."""
    if not isinstance(value, str) or not value.strip():
        raise FactValidationError(f"{context}: '{field_name}' must be a non-empty string.")
    return value.strip()


def _validate_finite_number(value: Any, field_name: str, context: str) -> float:
    """Ensure numeric values are finite floats (rejecting bool, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FactValidationError(f"{context}: '{field_name}' must be a finite number.")
    fval = float(value)
    if not math.isfinite(fval):
        raise FactValidationError(f"{context}: '{field_name}' must be finite, got {value!r}.")
    return fval


def _enforce_pit(
    published_at: str,
    known_at: str,
    decision_dt: datetime,
    decision_at_raw: str,
    context: str,
) -> None:
    """Enforce strict PIT causality: published_at <= known_at <= decision_at."""
    pub_dt = _parse_iso_timestamp(published_at, f"{context}.published_at")
    known_dt = _parse_iso_timestamp(known_at, f"{context}.known_at")

    if pub_dt > known_dt:
        raise PITViolationError(
            f"{context}: PIT violation — published_at ({published_at}) is after known_at ({known_at})."
        )
    if known_dt > decision_dt:
        raise PITViolationError(
            f"{context}: PIT violation — known_at ({known_at}) is after decision_at ({decision_at_raw})."
        )


def validate_fact_bundle(
    raw: dict[str, Any] | QualitativeFactBundle,
    decision_at: str,
    *,
    strict_accounting_tier: bool = False,
) -> QualitativeFactBundle:
    """Validate a QualitativeFactBundle fail-closed with strict PIT enforcement.

    When ``strict_accounting_tier=True``, accounting_facts must carry ``OFFICIAL_FILING`` (T1).
    """
    decision_dt = _parse_iso_timestamp(decision_at, "decision_at", end_of_day_if_date_only=True)

    if isinstance(raw, QualitativeFactBundle):
        payload: dict[str, Any] = raw.to_dict()
    elif isinstance(raw, dict):
        payload = dict(raw)
    else:
        raise FactValidationError(
            f"Expected dict or QualitativeFactBundle, got {type(raw).__name__}."
        )

    if "schema_version" not in payload:
        payload["schema_version"] = SCHEMA_VERSION
    if "decision_at" not in payload:
        payload["decision_at"] = decision_at
    if "accounting_facts" not in payload:
        payload["accounting_facts"] = []
    if "event_facts" not in payload:
        payload["event_facts"] = []

    for list_key in ("accounting_facts", "event_facts"):
        items = payload.get(list_key)
        if isinstance(items, list):
            normalized_items: list[Any] = []
            for item in items:
                if isinstance(item, (AccountingFootnoteFact, EventFact)):
                    normalized_items.append(item.to_dict())
                elif isinstance(item, dict):
                    item_copy = dict(item)
                    if isinstance(item_copy.get("source_tier"), SourceTier):
                        item_copy["source_tier"] = item_copy["source_tier"].value
                    normalized_items.append(item_copy)
                else:
                    normalized_items.append(item)
            payload[list_key] = normalized_items

    try:
        _BUNDLE_VALIDATOR.validate(payload)
    except JsonSchemaValidationError as exc:
        path = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise FactValidationError(f"Schema validation failed at {path}: {exc.message}") from exc

    instrument_id = _validate_non_empty_text(payload["instrument_id"], "instrument_id", "bundle")
    bundle_decision_at = _validate_non_empty_text(payload["decision_at"], "decision_at", "bundle")
    _parse_iso_timestamp(bundle_decision_at, "bundle.decision_at")

    validated_accounting: list[AccountingFootnoteFact] = []
    for idx, item in enumerate(payload["accounting_facts"]):
        ctx = f"accounting_facts[{idx}]"
        fact_type = _validate_non_empty_text(item["fact_type"], "fact_type", ctx)
        amount_cny = _validate_finite_number(item["amount_cny"], "amount_cny", ctx)
        source_url = _validate_http_url(item["source_url"], ctx)
        evidence_quote = _validate_non_empty_text(item["evidence_quote"], "evidence_quote", ctx)
        _enforce_pit(item["published_at"], item["known_at"], decision_dt, decision_at, ctx)
        tier = SourceTier(item["source_tier"])
        if strict_accounting_tier:
            validate_evidence_tier_for_action(tier, EvidenceAction.ACCOUNTING_ADJUSTMENT)

        raw_prov = item.get("already_provisioned_amount", 0.0)
        already_prov = _validate_finite_number(raw_prov, "already_provisioned_amount", ctx)
        if already_prov < 0.0:
            raise FactValidationError(f"{ctx}: already_provisioned_amount must be >= 0.")
        validated_accounting.append(
            AccountingFootnoteFact(
                fact_type=fact_type,
                amount_cny=amount_cny,
                published_at=item["published_at"].strip(),
                known_at=item["known_at"].strip(),
                source_tier=tier,
                source_url=source_url,
                evidence_quote=evidence_quote,
                evidence_id=str(item.get("evidence_id") or "").strip(),
                locator=str(item.get("locator") or "").strip(),
                content_hash=str(item.get("content_hash") or "").strip(),
                period_end=str(item.get("period_end") or "").strip(),
                unit=str(item.get("unit") or "CNY").strip() or "CNY",
                already_provisioned_amount=already_prov,
            )
        )

    validated_events: list[EventFact] = []
    for idx, item in enumerate(payload["event_facts"]):
        ctx = f"event_facts[{idx}]"
        event_type = _validate_non_empty_text(item["event_type"], "event_type", ctx)
        severity_level = _validate_non_empty_text(item["severity_level"], "severity_level", ctx)
        source_url = _validate_http_url(item["source_url"], ctx)
        evidence_quote = _validate_non_empty_text(item["evidence_quote"], "evidence_quote", ctx)
        _enforce_pit(item["published_at"], item["known_at"], decision_dt, decision_at, ctx)

        raw_exposure = item.get("revenue_exposure_pct")
        revenue_exposure_pct = (
            None
            if raw_exposure is None
            else _validate_finite_number(raw_exposure, "revenue_exposure_pct", ctx)
        )
        corroborated_count = safe_int(item.get("corroborated_count"), 1)

        validated_events.append(
            EventFact(
                event_type=event_type,
                severity_level=severity_level,
                published_at=item["published_at"].strip(),
                known_at=item["known_at"].strip(),
                source_tier=SourceTier(item["source_tier"]),
                source_url=source_url,
                evidence_quote=evidence_quote,
                revenue_exposure_pct=revenue_exposure_pct,
                corroborated_count=corroborated_count,
            )
        )

    return QualitativeFactBundle(
        instrument_id=instrument_id,
        decision_at=decision_at.strip(),
        accounting_facts=validated_accounting,
        event_facts=validated_events,
        schema_version=SCHEMA_VERSION,
    )
