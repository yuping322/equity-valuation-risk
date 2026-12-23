from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any


class GateAction(str, Enum):
    PASS = "PASS"
    WATCH = "WATCH"
    REDUCE = "REDUCE"
    VETO = "VETO"


@dataclass
class AdjustmentAuditEntry:
    slot: str
    line_item: str
    raw_value: float
    adjustment_amount: float
    clean_value: float
    source: str
    rationale: str
    overridden_heuristic: bool = False
    evidence_refs: list[str] = field(default_factory=list)
    evidence_locators: list[str] = field(default_factory=list)
    rule_version: str = ""
    replaced_amount: float | None = None

    def to_dict(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "slot": self.slot,
            "line_item": self.line_item,
            "raw_value": self.raw_value,
            "adjustment_amount": self.adjustment_amount,
            "clean_value": self.clean_value,
            "source": self.source,
            "rationale": self.rationale,
            "overridden_heuristic": self.overridden_heuristic,
        }
        if self.evidence_refs:
            base["evidence_refs"] = list(self.evidence_refs)
        if self.evidence_locators:
            base["evidence_locators"] = list(self.evidence_locators)
        if self.rule_version:
            base["rule_version"] = self.rule_version
        if self.replaced_amount is not None:
            base["replaced_amount"] = self.replaced_amount
        return base

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdjustmentAuditEntry:
        valid_fields = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**kwargs)


@dataclass
class GateResult:
    action: GateAction
    max_weight_cap: float
    fragility_score: float
    band: str
    veto_reasons: list[str]
    warnings: list[str]
    triggered_rules: list[str]
    combo_triggers: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value if isinstance(self.action, Enum) else str(self.action),
            "max_weight_cap": self.max_weight_cap,
            "fragility_score": self.fragility_score,
            "band": self.band,
            "veto_reasons": list(self.veto_reasons),
            "warnings": list(self.warnings),
            "triggered_rules": list(self.triggered_rules),
            "combo_triggers": list(self.combo_triggers),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GateResult:
        raw_action = data["action"]
        action = raw_action if isinstance(raw_action, GateAction) else GateAction(str(raw_action))
        return cls(
            action=action,
            max_weight_cap=data["max_weight_cap"],
            fragility_score=data["fragility_score"],
            band=data["band"],
            veto_reasons=list(data.get("veto_reasons", [])),
            warnings=list(data.get("warnings", [])),
            triggered_rules=list(data.get("triggered_rules", [])),
            combo_triggers=list(data.get("combo_triggers", [])),
        )


@dataclass
class NormalizedFinancials:
    clean_unrestricted_cash: float
    clean_debt: float
    clean_net_debt: float
    clean_nopat: float
    clean_fcf: float
    clean_invested_capital: float
    clean_roic: float | None
    clean_tangible_equity: float
    maintenance_capex: float
    adjustments: list[AdjustmentAuditEntry]
    archetype_supported: bool = True
    notes: list[str] = field(default_factory=list)
    normalization_window: dict[str, Any] = field(default_factory=dict)
    clean_roic_status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "clean_unrestricted_cash": self.clean_unrestricted_cash,
            "clean_debt": self.clean_debt,
            "clean_net_debt": self.clean_net_debt,
            "clean_nopat": self.clean_nopat,
            "clean_fcf": self.clean_fcf,
            "clean_invested_capital": self.clean_invested_capital,
            "clean_roic": self.clean_roic,
            "clean_roic_status": self.clean_roic_status,
            "clean_tangible_equity": self.clean_tangible_equity,
            "maintenance_capex": self.maintenance_capex,
            "adjustments": [adj.to_dict() for adj in self.adjustments],
            "archetype_supported": self.archetype_supported,
            "notes": list(self.notes),
        }
        if self.normalization_window:
            payload["normalization_window"] = json.loads(
                json.dumps(self.normalization_window, allow_nan=False)
            )
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizedFinancials:
        raw_adjustments = data.get("adjustments", [])
        adjustments = [
            adj if isinstance(adj, AdjustmentAuditEntry) else AdjustmentAuditEntry.from_dict(adj)
            for adj in raw_adjustments
        ]
        return cls(
            clean_unrestricted_cash=data["clean_unrestricted_cash"],
            clean_debt=data["clean_debt"],
            clean_net_debt=data["clean_net_debt"],
            clean_nopat=data["clean_nopat"],
            clean_fcf=data["clean_fcf"],
            clean_invested_capital=data["clean_invested_capital"],
            clean_roic=data.get("clean_roic"),
            clean_tangible_equity=data["clean_tangible_equity"],
            maintenance_capex=data["maintenance_capex"],
            adjustments=adjustments,
            archetype_supported=data.get("archetype_supported", True),
            notes=list(data.get("notes", [])),
            normalization_window=dict(data.get("normalization_window", {})),
            clean_roic_status=data.get("clean_roic_status", "ok"),
        )


@dataclass
class ExpectationsValuation:
    clean_asset_floor_per_share: float | None
    clean_epv_per_share: float | None
    clean_epv_band: dict[str, float]
    implied_5y_fcf_cagr: float | None
    base_rate_probability: float | None
    base_rate_sample_size: int
    regime_label: str
    wacc_used: float
    margin_of_safety_pct: float | None
    notes: list[str] = field(default_factory=list)
    blocked_metrics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "clean_asset_floor_per_share": self.clean_asset_floor_per_share,
            "clean_epv_per_share": self.clean_epv_per_share,
            "clean_epv_band": dict(self.clean_epv_band),
            "implied_5y_fcf_cagr": self.implied_5y_fcf_cagr,
            "base_rate_probability": self.base_rate_probability,
            "base_rate_sample_size": self.base_rate_sample_size,
            "regime_label": self.regime_label,
            "wacc_used": self.wacc_used,
            "margin_of_safety_pct": self.margin_of_safety_pct,
            "notes": list(self.notes),
        }
        if self.blocked_metrics:
            payload["blocked_metrics"] = list(self.blocked_metrics)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExpectationsValuation:
        return cls(
            clean_asset_floor_per_share=data.get("clean_asset_floor_per_share"),
            clean_epv_per_share=data.get("clean_epv_per_share"),
            clean_epv_band=dict(data.get("clean_epv_band", {})),
            implied_5y_fcf_cagr=data.get("implied_5y_fcf_cagr"),
            base_rate_probability=data.get("base_rate_probability"),
            base_rate_sample_size=data["base_rate_sample_size"],
            regime_label=data["regime_label"],
            wacc_used=data["wacc_used"],
            margin_of_safety_pct=data.get("margin_of_safety_pct"),
            notes=list(data.get("notes", [])),
            blocked_metrics=list(data.get("blocked_metrics", [])),
        )


@dataclass(kw_only=True)
class FundamentalVerdict:
    schema_version: str = "fundamental_verdict/1.0"
    instrument_id: str = ""
    symbol: str = ""
    name: str = ""
    as_of: str = ""
    decision_at: str = ""
    archetype: str = "INDUSTRIAL"
    quant_only_gate: GateResult
    augmented_gate: GateResult
    normalized: NormalizedFinancials
    expectations: ExpectationsValuation
    data_lineage: dict[str, Any] = field(default_factory=dict)
    deterministic_hash: str = ""

    def compute_hash(self) -> str:
        payload = self.to_dict()
        payload.pop("deterministic_hash", None)
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "instrument_id": self.instrument_id,
            "symbol": self.symbol,
            "name": self.name,
            "as_of": self.as_of,
            "decision_at": self.decision_at,
            "archetype": self.archetype,
            "quant_only_gate": self.quant_only_gate.to_dict(),
            "augmented_gate": self.augmented_gate.to_dict(),
            "normalized": self.normalized.to_dict(),
            "expectations": self.expectations.to_dict(),
            "data_lineage": json.loads(json.dumps(self.data_lineage, allow_nan=False)),
            "deterministic_hash": self.deterministic_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FundamentalVerdict:
        raw_q_gate = data["quant_only_gate"]
        quant_only_gate = (
            raw_q_gate if isinstance(raw_q_gate, GateResult) else GateResult.from_dict(raw_q_gate)
        )
        raw_a_gate = data["augmented_gate"]
        augmented_gate = (
            raw_a_gate if isinstance(raw_a_gate, GateResult) else GateResult.from_dict(raw_a_gate)
        )
        raw_norm = data["normalized"]
        normalized = (
            raw_norm
            if isinstance(raw_norm, NormalizedFinancials)
            else NormalizedFinancials.from_dict(raw_norm)
        )
        raw_exp = data["expectations"]
        expectations = (
            raw_exp
            if isinstance(raw_exp, ExpectationsValuation)
            else ExpectationsValuation.from_dict(raw_exp)
        )
        return cls(
            schema_version=data.get("schema_version", "fundamental_verdict/1.0"),
            instrument_id=data.get("instrument_id", ""),
            symbol=data.get("symbol", ""),
            name=data.get("name", ""),
            as_of=data.get("as_of", ""),
            decision_at=data.get("decision_at", ""),
            archetype=data.get("archetype", "INDUSTRIAL"),
            quant_only_gate=quant_only_gate,
            augmented_gate=augmented_gate,
            normalized=normalized,
            expectations=expectations,
            data_lineage=json.loads(json.dumps(data.get("data_lineage", {}), allow_nan=False)),
            deterministic_hash=data.get("deterministic_hash", ""),
        )
