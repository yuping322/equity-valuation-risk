"""Opt-in live Tushare Pro closed-loop integration tests.

Skipped automatically unless ``-m live`` AND ``TUSHARE_TOKEN`` are provided:
    TUSHARE_TOKEN=... python3 -m pytest -v -m live tests/live/test_live_closed_loop.py
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from equity_valuation_risk.providers.factory import build_ledger_provider

pytestmark = pytest.mark.live


def _require_tushare() -> str:
    tok = os.getenv("TUSHARE_TOKEN", "").strip()
    if not tok:
        pytest.skip("TUSHARE_TOKEN not set; skipping live closed-loop test.")
    return tok


def test_live_tushare_hardened_fields_and_provider_factory() -> None:
    _require_tushare()
    prov, label = build_ledger_provider("tushare")
    assert label == "tushare"
    ledger = prov.fetch_ledger("600519.SH", as_of="2026-12-20", lookback_years=3)
    assert ledger["symbol"] == "600519.SH"
    periods = ledger.get("periods") or []
    assert len(periods) >= 4
    latest = periods[-1]
    assert "restricted_cash_gap" in latest
    assert "restricted_cash_ratio" in latest
    assert "perpetual_bonds" in latest
    if latest["perpetual_bonds"] is not None:
        assert math.isfinite(float(latest["perpetual_bonds"]))
    if latest["restricted_cash_gap"] is not None:
        assert math.isfinite(float(latest["restricted_cash_gap"]))
        assert float(latest["restricted_cash_gap"]) >= 0.0
    assert ledger["governance"]["inquiry_data_verified"] is False
    assert "inquiry_letters" in ledger["provenance"]["unverified_governance_fields"]


def test_live_closed_loop_deep_thesis_review_refresh_and_fpe_v2(tmp_path: Path) -> None:
    _require_tushare()
    case_dir = tmp_path / "case_600519"
    state_dir = tmp_path / "state"

    def _run_evr(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "equity_valuation_risk.cli", *args],
            check=True,
            capture_output=True,
            text=True,
        )

    # 1. Live single-stock deep research via provider factory
    deep_out = json.loads(
        _run_evr(
            "research",
            "deep",
            "600519.SH",
            "--provider",
            "tushare",
            "--as-of",
            "2026-12-20",
            "--case",
            str(case_dir),
            "--state-dir",
            str(state_dir),
        ).stdout
    )
    assert deep_out["snapshot_id"]
    assert deep_out["provider"] == "tushare"
    assert (case_dir / "integrated" / "one_page_summary.md").is_file()
    assert (case_dir / "integrated" / "ic_memo.md").is_file()
    assert (case_dir / "ledger.json").is_file()

    # 2. Thesis init -> review --persist -> decide
    _run_evr(
        "thesis",
        "init",
        "--case",
        str(case_dir),
        "--symbol",
        "600519.SH",
        "--claim",
        "高端白酒高毛利护城河稳固",
        "--indicator",
        "gross_margin>=0.80",
        "--catalyst",
        "CAT_FY26|批价企稳回升|2027-06-30",
    )
    rev_out = json.loads(
        _run_evr("thesis", "review", "--case", str(case_dir), "--as-of", "2026-12-20", "--persist").stdout
    )
    assert rev_out["persisted"] is True
    assert rev_out["thesis_state"] in {"ON_TRACK", "STRENGTHENED", "NEEDS_INVESTIGATION", "FALSIFIED_DOWNGRADE"}

    dec_out = json.loads(
        _run_evr(
            "thesis",
            "decide",
            "--case",
            str(case_dir),
            "--action",
            "maintain",
            "--rationale",
            "Live smoke check: cash conversion and brand moat verified",
            "--as-of",
            "2026-12-20",
        ).stdout
    )
    assert dec_out["decision_count"] == 1

    # 3. Cross-case review
    review_json = json.loads(
        _run_evr("review", "--cases-dir", str(tmp_path), "--state-dir", str(state_dir), "--as-of", "2026-12-20", "--json").stdout
    )
    assert len(review_json["cases_scanned"]) == 1

    # 4. Price refresh locking WACC and EPV
    ledger_raw = json.loads((case_dir / "ledger.json").read_text(encoding="utf-8"))
    base_price = float((ledger_raw.get("market_data") or {}).get("price") or 1000.0)
    prices_file = tmp_path / "prices.json"
    prices_file.write_text(json.dumps({"600519.SH": round(base_price * 1.15, 2)}), encoding="utf-8")

    # Seed baseline snapshot MOS before refresh
    from equity_valuation_risk.research.event_store import ResearchEventStore

    store = ResearchEventStore(state_dir)
    prev_row = store.get_latest_official_snapshot_row(ledger_raw["instrument_id"])
    assert prev_row is not None
    prev_snap = store.load_snapshot_payload(prev_row["snapshot_id"])
    assert prev_snap is not None
    prev_exp = prev_snap["verdict"]["expectations"]
    prev_epv = prev_exp["clean_epv_per_share"]
    prev_wacc = prev_exp["wacc_used"]
    prev_mos = prev_exp["margin_of_safety_pct"]

    pr_out = json.loads(
        _run_evr(
            "research",
            "refresh-prices",
            "--case",
            str(case_dir),
            "--state-dir",
            str(state_dir),
            "--prices-json",
            str(prices_file),
            "--as-of",
            "2026-12-21",
            "--json",
        ).stdout
    )
    assert pr_out["refreshed_count"] == 1
    row = pr_out["refreshed"][0]
    if prev_wacc is not None and prev_wacc > 0:
        assert row["wacc_locked"] == pytest.approx(prev_wacc, rel=1e-9)
    if prev_epv is not None:
        assert row["current_epv_per_share"] == pytest.approx(prev_epv, rel=1e-9)
    if prev_mos is not None and row["margin_of_safety_pct"] is not None:
        assert row["margin_of_safety_pct"] < prev_mos

    # 5. Export FPE trading_restrictions/2.0
    verdict_path = case_dir / "raw" / "evr" / "verdict.json"
    fpe_out = tmp_path / "fpe_v2.json"
    _run_evr(
        "export-fpe",
        "--input",
        str(verdict_path),
        "--out",
        str(fpe_out),
        "--format",
        "fpe_v2",
        "--as-of",
        "2026-12-21",
    )
    fpe_payload = json.loads(fpe_out.read_text(encoding="utf-8"))
    assert fpe_payload["schema_version"] == "trading_restrictions/2.0"
    assert datetime.fromisoformat(fpe_payload["as_of"].replace("Z", "+00:00")).tzinfo is not None
    assert datetime.fromisoformat(fpe_payload["known_at"].replace("Z", "+00:00")).tzinfo is not None
    assert fpe_payload["per_symbol"]
