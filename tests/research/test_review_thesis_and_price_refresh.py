"""Tests for `evr thesis decide`, `evr review`, and `evr research refresh-prices`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.research.event_store import ResearchEventStore
from equity_valuation_risk.research.monitoring import load_thesis_ledger
from equity_valuation_risk.research.snapshot import ResearchRequest, build_research_snapshot


def _sample_ledger(symbol: str, *, price: float, gm: float, rev: float = 1000.0) -> dict[str, Any]:
    return {
        "instrument_id": f"CN:{symbol}",
        "symbol": symbol,
        "name": f"Co-{symbol}",
        "market": "CN",
        "industry": "机械设备",
        "as_of": "2026-04-15",
        "archetype": "INDUSTRIAL",
        "data_sources": ["offline_test"],
        "periods": [
            {
                "report_period": "2024-12-31",
                "published_date": "2025-04-01",
                "known_at": "2025-04-01",
                "period_type": "FY",
                "revenue": 900.0,
                "gross_profit": 900.0 * gm,
                "operating_profit": 180.0,
                "net_profit_parent": 135.0,
                "ocf": 160.0,
                "capex": 40.0,
                "da": 30.0,
                "monetary_funds": 250.0,
                "cash_and_equivalents_end": 250.0,
                "short_term_debt": 50.0,
                "long_term_debt": 100.0,
                "total_assets": 1200.0,
                "total_liabilities": 400.0,
                "parent_equity": 800.0,
                "audit_opinion": "STANDARD_UNQUALIFIED",
            },
            {
                "report_period": "2025-12-31",
                "published_date": "2026-04-01",
                "known_at": "2026-04-01",
                "period_type": "FY",
                "revenue": rev,
                "gross_profit": rev * gm,
                "operating_profit": 200.0,
                "net_profit_parent": 150.0,
                "ocf": 180.0,
                "capex": 50.0,
                "da": 35.0,
                "monetary_funds": 300.0,
                "cash_and_equivalents_end": 300.0,
                "short_term_debt": 40.0,
                "long_term_debt": 80.0,
                "total_assets": 1400.0,
                "total_liabilities": 450.0,
                "parent_equity": 950.0,
                "audit_opinion": "STANDARD_UNQUALIFIED",
            },
        ],
        "market_data": {
            "as_of": "2026-04-15",
            "price": price,
            "shares_outstanding": 100.0,
            "market_cap": price * 100.0,
            "risk_free_rate_10y": 0.025,
        },
        "governance": {"pledge_ratio_pct": 0.0, "is_st": False},
    }


def _run_evr(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "equity_valuation_risk.cli", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_thesis_init_review_persist_and_decide_lifecycle(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_600001"
    case_dir.mkdir()
    (case_dir / "ledger.json").write_text(
        json.dumps(_sample_ledger("600001.SH", price=20.0, gm=0.25), ensure_ascii=False),
        encoding="utf-8",
    )

    _run_evr(
        "thesis",
        "init",
        "--case",
        str(case_dir),
        "--symbol",
        "600001.SH",
        "--claim",
        "毛利率维持30%以上",
        "--expires",
        "2026-06-30",
        "--period-basis",
        "FY",
        "--consecutive",
        "2",
        "--indicator",
        "gross_margin>=0.30",
        "--catalyst",
        "CAT_1|新产线投产|2026-09-30",
    )

    rev_out = json.loads(
        _run_evr("thesis", "review", "--case", str(case_dir), "--as-of", "2026-04-15", "--persist").stdout
    )
    assert rev_out["thesis_state"] == "FALSIFIED_DOWNGRADE"
    assert rev_out["persisted"] is True

    # Human decision: revise claim and mark catalyst materialized
    dec1 = json.loads(
        _run_evr(
            "thesis",
            "decide",
            "--case",
            str(case_dir),
            "--action",
            "revise",
            "--rationale",
            "短期原料涨价压制毛利，下调验证周期但保留新产线逻辑",
            "--owner",
            "pm",
            "--as-of",
            "2026-04-20",
            "--new-claim",
            "新产线爬坡后毛利恢复",
            "--catalyst-id",
            "CAT_1",
            "--catalyst-status",
            "MATERIALIZED",
            "--catalyst-evidence",
            "4月公告投产",
        ).stdout
    )
    assert dec1["version"] == 2
    assert dec1["lifecycle_state"] == "ON_TRACK"
    assert dec1["decision_count"] == 1

    # Second decision: falsified
    dec2 = json.loads(
        _run_evr(
            "thesis",
            "decide",
            "--case",
            str(case_dir),
            "--action",
            "falsified",
            "--rationale",
            "下游价格战超预期",
            "--as-of",
            "2026-07-01",
        ).stdout
    )
    assert dec2["version"] == 3
    assert dec2["lifecycle_state"] == "FALSIFIED_DOWNGRADE"
    assert dec2["decision_count"] == 2

    rec = load_thesis_ledger(case_dir)
    assert len(rec.review_history) == 1
    assert len(rec.decisions) == 2
    assert rec.catalysts[0].status.value == "MATERIALIZED"
    assert rec.decisions[0]["previous_claim"] == "毛利率维持30%以上"
    assert rec.decisions[0]["new_claim"] == "新产线爬坡后毛利恢复"


def test_evr_review_aggregates_all_action_items(tmp_path: Path) -> None:
    cases_dir = tmp_path / "cases"
    c1 = cases_dir / "600001"
    c1.mkdir(parents=True)
    (c1 / "ledger.json").write_text(
        json.dumps(_sample_ledger("600001.SH", price=20.0, gm=0.25, rev=1000.0), ensure_ascii=False),
        encoding="utf-8",
    )
    (c1 / "inputs").mkdir()
    (c1 / "inputs" / "assumptions.json").write_text(
        json.dumps(
            {
                "version": "v1",
                "locked_forecasts": [
                    {"report_period": "2025-12-31", "metric": "revenue", "pre_guidance_forecast": 1400.0}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (c1 / "raw" / "evr").mkdir(parents=True)
    (c1 / "raw" / "evr" / "dossier.json").write_text(
        json.dumps(
            {
                "quantitative_triggers": [
                    {"trigger_code": "AR_SPIKE", "severity": "HIGH", "summary": "Receivables rose faster than revenue"}
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _run_evr(
        "thesis",
        "init",
        "--case",
        str(c1),
        "--symbol",
        "600001.SH",
        "--claim",
        "已到期假设",
        "--expires",
        "2026-03-31",
        "--indicator",
        "gross_margin>=0.30",
    )

    json_out = json.loads(_run_evr("review", "--cases-dir", str(cases_dir), "--as-of", "2026-05-01", "--json").stdout)
    assert len(json_out["cases_scanned"]) == 1
    assert len(json_out["expired_theses"]) == 1
    assert len(json_out["flagged_indicators"]) == 1
    assert len(json_out["large_forecast_errors"]) == 1
    assert len(json_out["pending_investigations"]) == 1
    assert json_out["total_action_items"] == 4

    md_out = _run_evr("review", "--cases-dir", str(cases_dir), "--as-of", "2026-05-01").stdout
    assert "定期复核清单" in md_out
    assert "到期投资逻辑（1）" in md_out
    assert "AR_SPIKE" in md_out


def test_evr_research_refresh_prices_locks_wacc_and_epv(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_600002"
    case_dir.mkdir()
    led = _sample_ledger("600002.SH", price=20.0, gm=0.40)
    (case_dir / "ledger.json").write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")

    # Seed initial official snapshot in archive with investigations & thesis_evaluations
    store = ResearchEventStore(case_dir / "archive")
    snap0 = build_research_snapshot(
        ResearchRequest(instrument_id="CN:600002.SH", decision_at="2026-04-15", mode="full"),
        led,
        status="official",
        investigations=[{"id": "INV_1", "title": "Check inventory", "priority": "HIGH", "status": "open"}],
        thesis_evaluations=[{"indicator_id": "GM", "outcome": "pass", "consecutive_deviations": 0}],
    )
    store.register_snapshot(snap0, report_period="2025-12-31", promote_official=True)
    epv0 = snap0.verdict["expectations"]["clean_epv_per_share"]
    wacc0 = snap0.verdict["expectations"]["wacc_used"]
    mos0 = snap0.verdict["expectations"]["margin_of_safety_pct"]

    prices_file = tmp_path / "prices.json"
    prices_file.write_text(json.dumps({"600002.SH": 35.0}), encoding="utf-8")

    res = json.loads(
        _run_evr(
            "research",
            "refresh-prices",
            "--case",
            str(case_dir),
            "--prices-json",
            str(prices_file),
            "--as-of",
            "2026-05-10",
            "--json",
        ).stdout
    )
    assert res["refreshed_count"] == 1
    row = res["refreshed"][0]
    assert row["wacc_locked"] == pytest.approx(wacc0, rel=1e-9)
    assert row["current_epv_per_share"] == pytest.approx(epv0, rel=1e-9)
    assert row["margin_of_safety_pct"] < mos0
    assert (case_dir / "integrated" / "one_page_summary.md").is_file()
    refreshed_payload = store.load_snapshot_payload(row["snapshot_id"])
    assert refreshed_payload is not None
    assert refreshed_payload["investigations"][0]["id"] == "INV_1"
    assert refreshed_payload["modules"]["thesis_monitoring"]["metrics"]["evaluations"][0]["indicator_id"] == "GM"
