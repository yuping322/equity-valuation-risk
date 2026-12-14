"""Unit tests for common.paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from equity_valuation_risk.common.paths import (
    default_cache_dir,
    default_state_dir,
    valuation_peers_cache_dir,
)


def test_cache_and_state_dir_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_override = tmp_path / "custom_cache"
    state_override = tmp_path / "custom_state"
    monkeypatch.setenv("EVR_CACHE_DIR", str(cache_override))
    monkeypatch.setenv("EVR_STATE_DIR", str(state_override))

    assert default_cache_dir() == cache_override
    assert valuation_peers_cache_dir() == cache_override / "valuation_peers"
    assert default_state_dir() == state_override
