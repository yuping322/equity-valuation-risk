"""Structured research module results, explicit DataGap declarations, and versioned rule loader."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CONTRACTS_DIR = _REPO_ROOT / "contracts"


class ModuleStatus(str, Enum):
    """Execution status of an individual research module."""

    OK = "ok"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    NOT_APPLICABLE = "not_applicable"


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float {value!r} is forbidden in research outputs")
        return 0.0 if value == 0.0 else value
    if isinstance(value, dict):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    return value


@dataclass(frozen=True)
class DataGap:
    """Explicit declaration of a missing input, blocked metrics, and remediation path."""

    gap_id: str
    module: str
    missing_field: str
    missing_reason: str
    blocked_metrics: tuple[str, ...]
    fallback_method: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gap_id": self.gap_id,
            "module": self.module,
            "missing_field": self.missing_field,
            "missing_reason": self.missing_reason,
            "blocked_metrics": list(self.blocked_metrics),
            "fallback_method": self.fallback_method,
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class ResearchModuleResult:
    """Standardized output contract for every research engine module."""

    module: str
    status: ModuleStatus
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    assumption_refs: tuple[str, ...] = ()
    gaps: tuple[DataGap, ...] = ()
    warnings: tuple[str, ...] = ()
    model_version: str = "1.0.0"

    def __post_init__(self) -> None:
        if not isinstance(self.status, ModuleStatus):
            object.__setattr__(self, "status", ModuleStatus(self.status))

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "status": self.status.value,
            "metrics": _sanitize_json_value(self.metrics),
            "evidence_refs": list(self.evidence_refs),
            "assumption_refs": list(self.assumption_refs),
            "gaps": [g.to_dict() for g in self.gaps],
            "warnings": list(self.warnings),
            "model_version": self.model_version,
        }


def _load_schema(rel_path: str) -> dict[str, Any]:
    path = _CONTRACTS_DIR / rel_path
    return json.loads(path.read_text(encoding="utf-8"))


def validate_data_gap(gap: DataGap | dict[str, Any]) -> None:
    """Validate a DataGap object or dict against contracts/schemas/data_gap.schema.json."""
    schema = _load_schema("schemas/data_gap.schema.json")
    payload = gap.to_dict() if isinstance(gap, DataGap) else gap
    Draft202012Validator(schema).validate(payload)


def load_research_rules(version: str = "v1.0.0") -> dict[str, Any]:
    """Load and schema-validate a versioned fundamental research rules config."""
    schema = _load_schema("rules/research_rules.schema.json")
    rules_path = _CONTRACTS_DIR / "rules" / f"research_rules.{version}.json"
    if not rules_path.exists():
        raise FileNotFoundError(f"Research rules version {version!r} not found at {rules_path}")
    payload: dict[str, Any] = json.loads(rules_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(payload)
    return payload


__all__ = [
    "DataGap",
    "ModuleStatus",
    "ResearchModuleResult",
    "load_research_rules",
    "validate_data_gap",
]
