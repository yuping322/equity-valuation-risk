#!/usr/bin/env python3
"""Feature registry & canonical alias resolution for Risk Monitor."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.paths import risk_monitor_templates_dir
from equity_valuation_risk.common.numerics import safe_int

DEFAULT_REGISTRY_PATH = risk_monitor_templates_dir() / "feature-registry.json"


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    aliases: tuple[str, ...]
    type: str
    unit: str
    tier: int
    primary_source: str
    fallback_source: str | None
    ttl_seconds: int
    description: str


@dataclass
class FeatureValue:
    """Single feature observation with provenance and data quality metadata."""

    value: Any
    as_of: str = ""
    source: str = "unknown"
    quality: str = "ok"  # ok | stale | missing | error
    estimated: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.value, float) and not math.isfinite(self.value):
            self.value = None
            self.quality = "missing"

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "as_of": self.as_of,
            "source": self.source,
            "quality": self.quality,
            "estimated": self.estimated,
            "note": self.note,
        }


class FeatureRegistry:
    """Loads templates/feature-registry.json and resolves canonical feature names."""

    def __init__(self, registry_path: Path | None = None) -> None:
        self.registry_path = registry_path or DEFAULT_REGISTRY_PATH
        self.specs: dict[str, FeatureSpec] = {}
        self.alias_to_canonical: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        for canonical, meta in raw.get("features", {}).items():
            aliases = tuple(meta.get("aliases", []))
            spec = FeatureSpec(
                name=canonical,
                aliases=aliases,
                type=meta.get("type", "number"),
                unit=meta.get("unit", ""),
                tier=safe_int(meta.get("tier"), 1),
                primary_source=meta.get("primary_source", ""),
                fallback_source=meta.get("fallback_source"),
                ttl_seconds=safe_int(meta.get("ttl_seconds"), 3600),
                description=meta.get("description", ""),
            )
            self.specs[canonical] = spec
            self.alias_to_canonical[canonical] = canonical
            for alias in aliases:
                self.alias_to_canonical[alias] = canonical

    def resolve(self, name: str) -> str | None:
        """Return canonical feature name for a canonical name or alias, or None."""
        return self.alias_to_canonical.get(name)

    def is_registered(self, name: str) -> bool:
        return name in self.alias_to_canonical

    def get_spec(self, name: str) -> FeatureSpec | None:
        canonical = self.resolve(name)
        return self.specs.get(canonical) if canonical else None

    def expand_feature_map(
        self, raw_features: dict[str, Any]
    ) -> dict[str, FeatureValue]:
        """Normalize a raw dict (values or FeatureValue objects) into canonical + alias keys.

        Both canonical names and all registered aliases point to the same FeatureValue
        so existing rules using legacy aliases evaluate seamlessly without losing provenance.
        """
        canonical_map: dict[str, FeatureValue] = {}
        passthrough: dict[str, FeatureValue] = {}

        for key, val in raw_features.items():
            fv = (
                val
                if isinstance(val, FeatureValue)
                else FeatureValue(
                    value=val,
                    quality="missing" if val is None else "ok",
                    source="input",
                )
            )
            canonical = self.resolve(key)
            if canonical is None:
                passthrough[key] = fv
            else:
                # Prefer non-missing over missing if both alias and canonical are passed
                existing = canonical_map.get(canonical)
                if existing is None or (existing.quality == "missing" and fv.quality != "missing"):
                    canonical_map[canonical] = fv

        expanded: dict[str, FeatureValue] = dict(passthrough)
        for canonical, fv in canonical_map.items():
            expanded[canonical] = fv
            spec = self.specs[canonical]
            for alias in spec.aliases:
                expanded[alias] = fv
        return expanded
