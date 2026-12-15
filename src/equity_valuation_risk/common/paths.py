"""Centralized package resource paths and configurable runtime cache/state directories."""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def valuation_root() -> Path:
    return PACKAGE_ROOT / "valuation"


def valuation_examples_dir() -> Path:
    return valuation_root() / "examples"


def risk_monitor_root() -> Path:
    return PACKAGE_ROOT / "risk_monitor"


def risk_monitor_rules_dir() -> Path:
    return risk_monitor_root() / "rules"


def risk_monitor_templates_dir() -> Path:
    return risk_monitor_root() / "templates"


def risk_monitor_fixtures_dir() -> Path:
    return risk_monitor_root() / "fixtures"


def risk_monitor_legacy_dir() -> Path:
    return risk_monitor_root() / "legacy_skills"


def forensics_root() -> Path:
    return PACKAGE_ROOT / "forensics"


def forensics_contracts_dir() -> Path:
    return forensics_root() / "contracts"


def forensics_examples_dir() -> Path:
    return forensics_root() / "examples"


def deep_research_root() -> Path:
    return PACKAGE_ROOT / "deep_research"


def deep_research_contracts_dir() -> Path:
    return deep_research_root() / "contracts"


def deep_research_rules_dir() -> Path:
    return deep_research_root() / "rules"


def deep_research_examples_dir() -> Path:
    return deep_research_root() / "examples"


def earnings_root() -> Path:
    return PACKAGE_ROOT / "earnings"


def earnings_examples_dir() -> Path:
    return earnings_root() / "examples"


def earnings_schemas_dir() -> Path:
    return earnings_root() / "schemas"


def default_research_dir() -> Path:
    """Return the root directory for research cases, configurable via EVR_RESEARCH_DIR."""
    override = os.getenv("EVR_RESEARCH_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.cwd() / "research_cases"


def default_cache_dir() -> Path:
    """Return a writable cache directory configurable via EVR_CACHE_DIR."""
    override = os.getenv("EVR_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.getenv("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "equity-valuation-risk"


def default_state_dir() -> Path:
    """Return a writable runtime state directory configurable via EVR_STATE_DIR."""
    override = os.getenv("EVR_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.getenv("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "equity-valuation-risk"


def valuation_peers_cache_dir() -> Path:
    return default_cache_dir() / "valuation_peers"
