"""Opt-in live Tushare Pro smoke tests across 5 representative A-share archetypes.

Skipped automatically unless both ``-m live`` AND ``TUSHARE_TOKEN`` are provided:
    TUSHARE_TOKEN=... pytest -m live tests/live/test_live_smoke.py
"""

from __future__ import annotations

import os

import pytest

from equity_valuation_risk.providers.doctor import run_provider_doctor
from equity_valuation_risk.providers.tushare_provider import TushareProvider

pytestmark = pytest.mark.live

REPRESENTATIVE_ASHARES = (
    ("600519.SH", "consumer_leader"),
    ("000333.SZ", "manufacturing"),
    ("601899.SH", "cyclical_resources"),
    ("300760.SZ", "high_rd_medtech"),
    ("601398.SH", "bank_financial"),
)


def _require_tushare() -> str:
    tok = os.getenv("TUSHARE_TOKEN", "").strip()
    if not tok:
        pytest.skip("TUSHARE_TOKEN not set; skipping live smoke test.")
    return tok


def test_live_provider_doctor_tushare() -> None:
    _require_tushare()
    report = run_provider_doctor(check_network=True)
    ts_status = next(p for p in report.providers if p.name == "tushare")
    assert ts_status.configured is True
    assert ts_status.probe_ok is True, f"Tushare probe failed: {ts_status.detail}"


@pytest.mark.parametrize("symbol,archetype", REPRESENTATIVE_ASHARES)
def test_live_tushare_fetch_ledger_five_archetypes(symbol: str, archetype: str) -> None:
    tok = _require_tushare()
    tp = TushareProvider(token=tok)
    ledger = tp.fetch_ledger(symbol, as_of="2026-12-20", lookback_years=3)
    assert ledger["symbol"] == symbol, f"Mismatch for {archetype}"
    assert len(ledger.get("periods") or []) >= 4, f"Insufficient periods for {symbol} ({archetype})"
