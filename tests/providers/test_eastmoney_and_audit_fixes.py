"""Regression tests for EastMoney shares/price population, YTD cash-yield annualization,
latest TTM FCF reporting, and incremental 52W cache checkpointing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.gate.rules import evaluate_cash_debt_paradox
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.normalizer.engine import normalize_ledger
from equity_valuation_risk.providers.eastmoney_provider import (
    EMWEB_CAPITAL_URL,
    GTIMG_KLINE_URL,
    EastMoneyProvider,
)
from equity_valuation_risk.providers.market_snapshot import (
    _load_or_update_daily_adj_52w,
)
from equity_valuation_risk.research.review import render_one_page_summary_zh


def test_eastmoney_populates_pit_shares_price_and_market_cap():
    def fake_get_json(url: str, params: dict[str, Any] | None) -> Any:
        if url == EMWEB_CAPITAL_URL:
            return {
                "gbgc": [
                    {"END_DATE": "2026-12-31 00:00:00", "TOTAL_SHARES": 9_999_999_999},  # future
                    {"END_DATE": "2026-06-30 00:00:00", "TOTAL_SHARES": 3_467_957_405},
                ]
            }
        if url == GTIMG_KLINE_URL:
            return {
                "code": 0,
                "data": {
                    "sz000807": {
                        "day": [
                            ["2026-12-21", "20.10", "20.15", "20.30", "20.00", "1000"],
                            ["2026-12-22", "20.20", "20.28", "20.40", "20.10", "1200"],
                            ["2026-12-25", "25.00", "25.00", "25.00", "25.00", "1200"],  # future
                        ]
                    }
                },
            }
        return {"result": {"data": []}, "data": []}

    prov = EastMoneyProvider(get_json_fn=fake_get_json)
    out = prov.fetch_ledger("000807.SZ", as_of="2026-12-22", lookback_years=2)
    md = out["market_data"]
    assert md["shares_outstanding"] == 3_467_957_405.0
    assert md["price"] == 20.28
    assert md["market_cap"] == round(20.28 * 3_467_957_405.0, 2)


def test_cash_debt_paradox_annualizes_ytd_interest_income():
    """A Q3 YTD period with 9-month interest income should be annualized (* 4/3) before threshold check."""
    prev = FinancialPeriod(
        report_period="2025FY",
        published_date="2026-03-20",
        known_at="2026-03-20",
        period_type="FY",
        monetary_funds=30.0,
        cash_and_equivalents_end=30.0,
        total_assets=400.0,
        short_term_debt=40.0,
        interest_income=0.80,
    )
    # 9-month interest_income = 1.05 on avg cash (30 + 150)/2 = 90 -> raw 1.17% (< 1.2%),
    # but annualized = 1.40 / 90 = 1.56% (>= 1.5% healthy guard) -> should NOT trigger WATCH.
    latest_q3 = FinancialPeriod(
        report_period="2026Q3",
        published_date="2026-10-20",
        known_at="2026-10-20",
        period_type="Q3",
        monetary_funds=150.0,
        cash_and_equivalents_end=145.0,
        total_assets=500.0,
        short_term_debt=90.0,
        interest_income=1.05,
    )
    outcome = evaluate_cash_debt_paradox([prev, latest_q3], AccountingArchetype.INDUSTRIAL)
    assert outcome.triggered is False
    assert outcome.metrics["implied_interest_yield"] > 0.015


def test_normalizer_exposes_latest_ttm_fcf_and_one_page_summary_renders_it():
    periods = [
        FinancialPeriod(
            report_period="2024FY",
            published_date="2025-04-15",
            known_at="2025-04-15",
            period_type="FY",
            revenue=1000.0,
            operating_profit=120.0,
            net_profit_parent=90.0,
            ocf=150.0,
            capex=200.0,  # FY24 FCF = -50
            da=40.0,
            monetary_funds=100.0,
            cash_and_equivalents_end=100.0,
            total_assets=1200.0,
            total_liabilities=600.0,
            parent_equity=600.0,
        ),
        FinancialPeriod(
            report_period="2025Q3",
            published_date="2025-10-25",
            known_at="2025-10-25",
            period_type="Q3",
            revenue=800.0,
            operating_profit=90.0,
            net_profit_parent=70.0,
            ocf=110.0,
            capex=150.0,  # 25Q3 YTD FCF = -40
            da=30.0,
            monetary_funds=110.0,
            cash_and_equivalents_end=110.0,
            total_assets=1250.0,
            total_liabilities=610.0,
            parent_equity=640.0,
        ),
        FinancialPeriod(
            report_period="2025FY",
            published_date="2026-04-15",
            known_at="2026-04-15",
            period_type="FY",
            revenue=1100.0,
            operating_profit=130.0,
            net_profit_parent=100.0,
            ocf=170.0,
            capex=220.0,  # FY25 FCF = -50
            da=45.0,
            monetary_funds=120.0,
            cash_and_equivalents_end=120.0,
            total_assets=1300.0,
            total_liabilities=620.0,
            parent_equity=680.0,
        ),
        FinancialPeriod(
            report_period="2026Q3",
            published_date="2026-10-25",
            known_at="2026-10-25",
            period_type="Q3",
            revenue=1000.0,
            operating_profit=150.0,
            net_profit_parent=120.0,
            ocf=210.0,
            capex=130.0,  # 26Q3 YTD FCF = +80 -> TTM FCF = 80 + (-50) - (-40) = +70
            da=35.0,
            monetary_funds=180.0,
            cash_and_equivalents_end=180.0,
            total_assets=1400.0,
            total_liabilities=620.0,
            parent_equity=780.0,
        ),
    ]
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600309",
        symbol="600309.SH",
        name="TestChem",
        as_of="2026-12-22",
        periods=periods,
    )
    norm = normalize_ledger(ledger, decision_at="2026-12-22")
    assert norm.normalization_window["latest_ttm_fcf"] == 70.0

    snap = {
        "symbol": "600309.SH",
        "name": "TestChem",
        "decision_at": "2026-12-22",
        "status": "official",
        "verdict": {
            "symbol": "600309.SH",
            "as_of": "2026-12-22",
            "data_lineage": {"latest_report_period": "2026Q3"},
            "normalized": norm.to_dict(),
            "augmented_gate": {"action": "PASS", "fragility_score": 0.0},
            "expectations": {},
        },
        "modules": {
            "quality_and_capital_allocation": {"metrics": {"annual_series": []}},
        },
    }
    md = render_one_page_summary_zh(snap)
    assert "最新 TTM FCF = 70.00" in md


def test_daily_adj_52w_writes_incremental_checkpoints(tmp_path: Path):
    class FakeTushare:
        def query_table(self, api: str, params: dict[str, Any], **_kw: Any) -> list[dict[str, Any]]:
            if api == "daily":
                return [{"ts_code": "000001.SZ", "high": 12.0, "low": 10.0, "close": 11.0}]
            if api == "adj_factor":
                return [{"ts_code": "000001.SZ", "adj_factor": 1.0}]
            return []

    open_days = [f"2026{(m // 28) + 1:02d}{(m % 28) + 1:02d}" for m in range(30)]
    cache_file = tmp_path / "daily_adj_52w.json"
    warnings: list[str] = []
    _load_or_update_daily_adj_52w(
        FakeTushare(),  # type: ignore[arg-type]
        as_of_iso="2026-12-22",
        latest_td=open_days[-1],
        open_days=open_days,
        cache_path=cache_file,
        warnings=warnings,
    )
    assert cache_file.exists()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert len(cached["days"]) == 30
