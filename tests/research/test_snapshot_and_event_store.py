"""P0 Task 06 tests: versioned research snapshots, price-refresh invariance, and SQLite event replay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.research.event_store import (
    ResearchEventStore,
    check_data_readiness,
)
from equity_valuation_risk.research.snapshot import (
    ResearchRequest,
    build_research_snapshot,
)


def _sample_ledger(
    *,
    periods: list[dict[str, Any]],
    price: float = 10.0,
    as_of: str = "2025-05-01",
) -> dict[str, Any]:
    return {
        "instrument_id": "CN:600519",
        "symbol": "600519.SH",
        "name": "Demo Liquor",
        "as_of": as_of,
        "archetype": "INDUSTRIAL",
        "periods": periods,
        "market_data": {
            "as_of": as_of,
            "price": price,
            "shares_outstanding": 100.0,
            "market_cap": price * 100.0,
            "risk_free_rate_10y": 0.022,
        },
        "governance": {},
        "data_sources": ["corpus:test"],
    }


def _fy_period(
    report_period: str,
    known_at: str,
    op: float,
    restatement_diff: float = 0.0,
    restatement_reason: str = "",
) -> dict[str, Any]:
    return {
        "report_period": report_period,
        "published_date": known_at[:10],
        "known_at": known_at,
        "revenue": op * 3.0,
        "operating_profit": op,
        "net_profit_parent": op * 0.75,
        "deducted_net_profit": op * 0.75,
        "ocf": op * 0.85,
        "capex": 10.0,
        "da": 10.0,
        "monetary_funds": 50.0,
        "cash_and_equivalents_end": 50.0,
        "interest_income": 1.0,
        "short_term_debt": 0.0,
        "long_term_debt": 0.0,
        "accounts_receivable": 10.0,
        "inventory": 10.0,
        "total_assets": 400.0,
        "total_liabilities": 100.0,
        "parent_equity": 300.0,
        "restatement_net_profit_diff": restatement_diff,
        "restatement_reason": restatement_reason,
    }


def test_price_refresh_locks_wacc_and_keeps_epv_invariant() -> None:
    """Design doc §9.2: price-only refresh keeps EPV unchanged while updating MoS and implied CAGR."""
    ledger_p10 = _sample_ledger(periods=[_fy_period("2024FY", "2025-04-20", 100.0)], price=10.0)
    req1 = ResearchRequest(instrument_id="CN:600519", decision_at="2025-05-01T16:00:00+08:00", mode="full")
    snap1 = build_research_snapshot(req1, ledger_p10)

    ledger_p15 = _sample_ledger(periods=[_fy_period("2024FY", "2025-04-20", 100.0)], price=15.0, as_of="2025-05-02")
    req2 = ResearchRequest(
        instrument_id="CN:600519",
        decision_at="2025-05-02T16:00:00+08:00",
        mode="price_refresh",
        previous_snapshot_id=snap1.snapshot_id,
    )
    snap2 = build_research_snapshot(req2, ledger_p15, previous_snapshot=snap1)

    exp1 = snap1.verdict["expectations"]
    exp2 = snap2.verdict["expectations"]
    assert exp2["wacc_used"] == pytest.approx(exp1["wacc_used"], rel=1e-12)
    assert exp2["clean_epv_per_share"] == pytest.approx(exp1["clean_epv_per_share"], rel=1e-12)
    assert exp2["margin_of_safety_pct"] < exp1["margin_of_safety_pct"]
    assert exp2["implied_5y_fcf_cagr"] > exp1["implied_5y_fcf_cagr"]
    assert snap2.changes["initial_archive"] is False


def test_offline_event_replay_dedup_waiting_official_restatement_and_backfill(tmp_path: Path) -> None:
    """Replay full disclosure lifecycle: dedup -> preliminary -> waiting_data -> official -> restatement -> backfill."""
    store = ResearchEventStore(tmp_path / "research_root")

    # 1. Initial 2024FY official archive
    k_2024, dup = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2024fy",
        event_type="periodic_report",
        report_period="2024FY",
        published_at="2025-04-20T18:00:00+08:00",
        ingested_at="2025-04-20T18:05:00+08:00",
        payload={"title": "2024 Annual Report"},
    )
    assert dup is False
    # Duplicate arrival is idempotent
    k_2024_dup, dup2 = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2024fy",
        event_type="periodic_report",
        report_period="2024FY",
        published_at="2025-04-20T18:00:00+08:00",
        ingested_at="2025-04-20T18:06:00+08:00",
        payload={"title": "2024 Annual Report"},
    )
    assert dup2 is True
    assert k_2024_dup == k_2024

    ledger_2024 = _sample_ledger(periods=[_fy_period("2024FY", "2025-04-20", 100.0)], as_of="2025-04-21")
    res_2024 = store.process_event(k_2024, ledger=ledger_2024, decision_at="2025-04-21T09:30:00+08:00")
    assert res_2024.status == "official_done"
    assert res_2024.is_latest_official is True
    assert res_2024.notification_created is True

    latest = store.get_latest_official_snapshot_row("CN:600519")
    assert latest is not None
    assert latest["snapshot_id"] == res_2024.snapshot_id
    snap_dir = Path(latest["snapshot_dir"])
    for fname in ("manifest.json", "research.json", "summary.md", "changes.json", "investigations.json"):
        assert (snap_dir / fname).exists()
    manifest = json.loads((snap_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "research.json" in manifest["artifact_hashes"]

    # 2. Preliminary earnings forecast must NOT overwrite latest official pointer
    k_fc, _ = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2025fy-forecast",
        event_type="earnings_forecast",
        report_period="2025FY",
        published_at="2026-01-20T18:00:00+08:00",
        ingested_at="2026-01-20T18:05:00+08:00",
        payload={"title": "2025 Earnings Forecast"},
    )
    res_fc = store.process_event(k_fc, ledger=ledger_2024, decision_at="2026-01-21T09:30:00+08:00")
    assert res_fc.status == "preliminary_done"
    assert res_fc.is_latest_official is False
    assert store.get_latest_official_snapshot_row("CN:600519")["snapshot_id"] == res_2024.snapshot_id  # type: ignore[index]

    # 3. 2025FY official announcement arrives, but structured ledger still only has 2024FY -> waiting_data
    k_2025, _ = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2025fy",
        event_type="periodic_report",
        report_period="2025FY",
        published_at="2026-04-20T18:00:00+08:00",
        ingested_at="2026-04-20T18:05:00+08:00",
        payload={"title": "2025 Annual Report"},
    )
    res_wait = store.process_event(k_2025, ledger=ledger_2024, decision_at="2026-04-21T09:30:00+08:00")
    assert res_wait.status == "waiting_data"
    assert store.get_latest_official_snapshot_row("CN:600519")["snapshot_id"] == res_2024.snapshot_id  # type: ignore[index]

    # 4. Structured 2025FY ledger becomes ready -> promotes official pointer
    ledger_2025 = _sample_ledger(
        periods=[
            _fy_period("2024FY", "2025-04-20", 100.0),
            _fy_period("2025FY", "2026-04-20", 120.0),
        ],
        as_of="2026-04-21",
    )
    res_2025 = store.process_event(k_2025, ledger=ledger_2025, decision_at="2026-04-21T10:00:00+08:00")
    assert res_2025.status == "official_done"
    assert res_2025.is_latest_official is True
    assert store.get_latest_official_snapshot_row("CN:600519")["snapshot_id"] == res_2025.snapshot_id  # type: ignore[index]

    # 5. Restatement event waits until restatement diff exists, then updates official snapshot
    k_restate, _ = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2025fy-restate",
        event_type="restatement",
        report_period="2025FY",
        revision=2,
        published_at="2026-05-10T18:00:00+08:00",
        ingested_at="2026-05-10T18:05:00+08:00",
        payload={"title": "2025 Annual Report Restatement"},
    )
    ready_before, _ = check_data_readiness(ledger_2025, "2025FY", "2026-05-11", require_restatement=True)
    assert ready_before is False

    ledger_2025_r2 = _sample_ledger(
        periods=[
            _fy_period("2024FY", "2025-04-20", 100.0),
            _fy_period("2025FY", "2026-05-10", 110.0, restatement_diff=-7.5, restatement_reason="revenue_cutoff"),
        ],
        as_of="2026-05-11",
    )
    res_r2 = store.process_event(k_restate, ledger=ledger_2025_r2, decision_at="2026-05-11T09:30:00+08:00")
    assert res_r2.status == "official_done"
    assert res_r2.is_latest_official is True
    # Original 2024FY immutable snapshot still intact on disk
    assert (snap_dir / "research.json").exists()

    # 6. Late-arriving older period (2023FY) becomes backfill and MUST NOT overwrite 2025FY official pointer
    k_old, _ = store.ingest_event(
        instrument_id="CN:600519",
        source="cninfo",
        announcement_id="ann-2023fy-late",
        event_type="periodic_report",
        report_period="2023FY",
        published_at="2024-04-20T18:00:00+08:00",
        ingested_at="2026-05-12T09:00:00+08:00",
        payload={"title": "Late 2023 Annual Report"},
    )
    ledger_with_2023 = _sample_ledger(
        periods=[
            _fy_period("2023FY", "2024-04-20", 90.0),
            _fy_period("2024FY", "2025-04-20", 100.0),
        ],
        as_of="2026-05-12",
    )
    res_old = store.process_event(k_old, ledger=ledger_with_2023, decision_at="2026-05-12T09:30:00+08:00")
    assert res_old.status == "official_done"
    assert res_old.is_latest_official is False
    assert store.get_latest_official_snapshot_row("CN:600519")["snapshot_id"] == res_r2.snapshot_id  # type: ignore[index]
    assert len(store.list_notifications("CN:600519")) == 3  # 2024FY, 2025FY, 2025FY-r2


def test_make_event_key_ignores_volatile_market_fields() -> None:
    from equity_valuation_risk.research.event_store import make_event_key

    base_payload: dict[str, Any] = {
        "symbol": "688815.SH",
        "headline": "2026-12-31 预增",
        "metrics": {"net_profit_yoy_pct": 300.0},
        "tier": "TIER3_MARKET",
        "price_context": {"price": 263.5, "mv_yi": 100.0},
    }
    changed_volatile = {
        **base_payload,
        "tier": "TIER2_POOL",
        "price_context": {"price": 270.0, "mv_yi": 102.5},
    }
    changed_content = {
        **base_payload,
        "metrics": {"net_profit_yoy_pct": 320.0},
    }
    k_base = make_event_key("CN:688815.SH", "tushare:forecast", "ann1", payload=base_payload)
    k_vol = make_event_key("CN:688815.SH", "tushare:forecast", "ann1", payload=changed_volatile)
    k_cnt = make_event_key("CN:688815.SH", "tushare:forecast", "ann1", payload=changed_content)
    assert k_base == k_vol
    assert k_base != k_cnt

