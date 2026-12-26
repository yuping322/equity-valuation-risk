"""Golden real A-share regression corpus (Bug-only freeze baseline).

Uses 6 real PIT A-share ledgers (as_of=2026-12-25) stored under
``tests/fixtures/golden_ashare/`` to guard against silent accounting, FQE,
normalizer, and expectations regressions that synthetic mocks miss.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.core.expectations.engine import evaluate_expectations
from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.core.normalizer import normalize_ledger
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.providers.market_snapshot import build_ashare_market_snapshot
from equity_valuation_risk.providers.tushare_provider import TushareProvider

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "golden_ashare"
AS_OF = "2026-12-25"
GOLDEN_TICKERS = (
    "600519.SH",  # Moutai: finance-company cash surplus / high-margin cash cow
    "000333.SZ",  # Midea: negative working capital compounder
    "601899.SH",  # Zijin: multi-year structural cyclical expansion
    "000858.SZ",  # Wuliangye: baijiu seasonality / cash conversion check
    "600309.SH",  # Wanhua: cyclical chemical leader
    "600690.SH",  # Haier: cross-border appliance leader
)


def _load_golden(ticker: str) -> tuple[dict[str, Any], CanonicalFinancialLedger]:
    raw = json.loads((FIXTURE_DIR / f"{ticker}.json").read_text(encoding="utf-8"))
    ledger = CanonicalFinancialLedger.from_dict(raw)
    return raw, ledger


def _run_pipeline(ticker: str) -> tuple[dict[str, Any], Any, Any, Any, dict[str, Any]]:
    raw, ledger = _load_golden(ticker)
    norm = normalize_ledger(ledger, decision_at=AS_OF)
    gate, _ = evaluate_gate(ledger, decision_at=AS_OF)
    exp = evaluate_expectations(ledger, norm, gate, decision_at=AS_OF)
    fqe_facts = ledger_to_fqe_facts(ledger, decision_at=AS_OF)
    fqe_res = evaluate_fqe(fqe_facts)
    return raw, norm, gate, exp, fqe_res


@pytest.mark.parametrize("ticker", GOLDEN_TICKERS)
def test_golden_corpus_smoke_and_finiteness(ticker: str) -> None:
    raw, norm, gate, exp, fqe_res = _run_pipeline(ticker)
    assert raw.get("industry"), f"{ticker} missing industry"
    assert math.isfinite(norm.clean_nopat) and norm.clean_nopat > 0.0
    assert math.isfinite(norm.clean_unrestricted_cash) and norm.clean_unrestricted_cash > 0.0
    assert math.isfinite(exp.clean_epv_per_share) and exp.clean_epv_per_share > 0.0
    assert gate.action.value != "VETO"

    verdict = fqe_res["verdict"]
    scores = verdict["scores"]
    assert 0.0 <= float(scores["overall"]) <= 1.0
    assert verdict["verdict"]["grade"] in {"A", "B", "C", "D"}


def test_golden_moutai_finance_company_cash_surplus() -> None:
    _, norm, gate, exp, fqe_res = _run_pipeline("600519.SH")
    assert gate.action.value == "PASS"
    assert norm.clean_unrestricted_cash > 1500e8
    assert norm.clean_net_debt < -1500e8
    assert exp.clean_epv_per_share > 800.0
    assert any("finance_company_cash_surplus" in n for n in norm.notes)

    scores = fqe_res["verdict"]["scores"]
    assert float(scores["accrual_quality"]) > 0.20
    assert float(scores["overall"]) > 0.55


def test_golden_midea_negative_wc_cash_cow() -> None:
    _, norm, gate, _, fqe_res = _run_pipeline("000333.SZ")
    assert gate.action.value == "PASS"
    assert norm.clean_net_debt < 0.0
    assert norm.clean_fcf >= 250e8

    verdict = fqe_res["verdict"]
    assert float(verdict["scores"]["accrual_quality"]) >= 0.85
    assert verdict["verdict"]["grade"] == "A"


def test_golden_zijin_structural_cyclical_expansion() -> None:
    _, norm, _, exp, fqe_res = _run_pipeline("601899.SH")
    assert any("cyclical_structural_expansion" in n for n in norm.notes)
    assert norm.clean_nopat >= 280e8
    assert norm.maintenance_capex <= 150e8
    assert norm.clean_fcf >= 220e8
    assert exp.implied_5y_fcf_cagr is not None and exp.implied_5y_fcf_cagr < 0.25
    assert fqe_res["verdict"]["verdict"]["grade"] in {"A", "B"}


def test_market_snapshot_emits_data_contract_warning_on_missing_q_dedt() -> None:
    n_stocks = 55
    tickers = [f"600{i:03d}.SH" for i in range(n_stocks)]

    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        params = payload.get("params") or {}
        if api == "trade_cal":
            return {"code": 0, "data": {"fields": ["cal_date"], "items": [["20261224"], ["20261225"]]}}
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [[tk, f"样本{i}", "制造业", "20100101"] for i, tk in enumerate(tickers)],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [[tk, 10.0, 12.0, 1.5, 2.0, 2.0, 1e6] for tk in tickers],
                },
            }
        if api == "fina_indicator_vip" and params.get("period") == "20260930":
            return {
                "code": 0,
                "data": {
                    "fields": [
                        "ts_code", "ann_date", "end_date", "update_flag", "profit_dedt",
                        "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "roe",
                        "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy", "q_netprofit_yoy",
                    ],
                    "items": [
                        [tk, "20261025", "20260930", "1", None, 10.0, 10.0, 30.0, 10.0, 12.0, 40.0, 1.0, None, None, None]
                        for tk in tickers
                    ],
                },
            }
        if api == "income_vip" and params.get("period") == "20260930":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp", "int_exp", "int_inc"],
                    "items": [[tk, "20261025", "20261025", "20260930", "1", 10e8, 10e8, 1e8, 1e7, 1e6, 5e6] for tk in tickers],
                },
            }
        if api == "balancesheet_vip" and params.get("period") == "20260930":
            return {
                "code": 0,
                "data": {
                    "fields": [
                        "ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap",
                        "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable",
                        "accounts_receiv", "oth_receiv", "inventories", "contract_liab", "adv_receipts", "goodwill",
                        "total_hldr_eqy_exc_min_int", "total_assets", "total_liab",
                    ],
                    "items": [[tk, "20261025", "20261025", "20260930", "1", 2e8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 5e7, 0.0, 5e7, 1e7, 0.0, 0.0, 8e8, 12e8, 4e8] for tk in tickers],
                },
            }
        if api == "cashflow_vip" and params.get("period") == "20260930":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "n_cashflow_act"],
                    "items": [[tk, "20261025", "20261025", "20260930", "1", 1.2e8] for tk in tickers],
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    _, meta = build_ashare_market_snapshot(
        AS_OF,
        tushare_provider=tp,
        cache_dir=None,
        fetch_val_history=False,
        fetch_daily_52w=False,
        fetch_pledge_stat=True,
    )
    assert meta["field_coverage_pct"]["q_dedt_yoy_pct"] == 0.0
    assert any("data_contract_warning: q_dedt_yoy_pct" in w for w in meta["warnings"])
    assert any("data_contract_warning: pledge_stat" in w for w in meta["warnings"])


def test_expectations_negative_epv_is_unsupported_not_fair() -> None:
    """Negative Clean EPV must classify as UNSUPPORTED rather than falling through to FAIR."""
    from equity_valuation_risk.core.ledger import AccountingArchetype, FinancialPeriod, MarketSnapshot
    from equity_valuation_risk.core.verdict import GateAction, GateResult, NormalizedFinancials

    ledger = CanonicalFinancialLedger(
        instrument_id="CN:688235",
        symbol="688235.SH",
        name="百济神州",
        as_of="2026-12-25",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-01",
                known_at="2025-04-01",
                revenue=2000.0,
                operating_profit=-300.0,
                net_profit_parent=-350.0,
                ocf=-200.0,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                revenue=2500.0,
                operating_profit=-250.0,
                net_profit_parent=-280.0,
                ocf=-150.0,
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-25",
            price=276.71,
            shares_outstanding=100.0,
            market_cap=27671.0,
            pe_ttm=None,
            pb=10.5,
            risk_free_rate_10y=0.025,
        ),
    )
    norm = NormalizedFinancials(
        clean_unrestricted_cash=100.0,
        clean_debt=500.0,
        clean_net_debt=400.0,
        clean_tangible_equity=500.0,
        clean_nopat=-200.0,
        clean_fcf=-150.0,
        clean_invested_capital=1000.0,
        clean_roic=0.10,
        maintenance_capex=10.0,
        adjustments=[],
        archetype_supported=True,
    )
    gate = GateResult(
        action=GateAction.PASS,
        max_weight_cap=0.10,
        fragility_score=15.0,
        band="LOW",
        veto_reasons=[],
        warnings=[],
        triggered_rules=[],
        combo_triggers=[],
    )
    ev = evaluate_expectations(ledger, norm, gate, decision_at="2026-12-25")
    assert ev.clean_epv_per_share is not None and ev.clean_epv_per_share <= 0.0
    assert ev.regime_label == "UNSUPPORTED"


def test_expectations_9m_vs_6m_does_not_trigger_false_growth_priced_in() -> None:
    """Comparing 9M Q3 cumulative net profit against 6M H1 must NOT trigger expanding_earnings."""
    from equity_valuation_risk.core.ledger import AccountingArchetype, FinancialPeriod, MarketSnapshot
    from equity_valuation_risk.core.verdict import GateAction, GateResult, NormalizedFinancials

    ledger = CanonicalFinancialLedger(
        instrument_id="CN:002054",
        symbol="002054.SZ",
        name="德美化工",
        as_of="2026-12-25",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2025-09-30",
                published_date="2025-10-25",
                known_at="2025-10-25",
                revenue=2200.0,
                operating_profit=120.0,
                net_profit_parent=100.0,
                ocf=110.0,
            ),
            FinancialPeriod(
                report_period="2026-06-30",
                published_date="2026-08-20",
                known_at="2026-08-20",
                revenue=1400.0,
                operating_profit=70.0,
                net_profit_parent=60.0,
                ocf=65.0,
            ),
            FinancialPeriod(
                report_period="2026-09-30",
                published_date="2026-10-25",
                known_at="2026-10-25",
                revenue=2100.0,
                operating_profit=105.0,
                net_profit_parent=90.0,  # YoY -10% vs 2025-09-30, but +50% vs 2026-06-30
                ocf=95.0,
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-25",
            price=20.0,
            shares_outstanding=100.0,
            market_cap=2000.0,
            pe_ttm=12.0,
            pb=1.2,
            risk_free_rate_10y=0.025,
        ),
    )
    norm = NormalizedFinancials(
        clean_unrestricted_cash=100.0,
        clean_debt=200.0,
        clean_net_debt=100.0,
        clean_tangible_equity=800.0,
        clean_nopat=80.0,
        clean_fcf=70.0,
        clean_invested_capital=1000.0,
        clean_roic=0.10,
        maintenance_capex=10.0,
        adjustments=[],
        archetype_supported=True,
    )
    gate = GateResult(
        action=GateAction.PASS,
        max_weight_cap=0.10,
        fragility_score=20.0,
        band="LOW",
        veto_reasons=[],
        warnings=[],
        triggered_rules=[],
        combo_triggers=[],
    )
    ev = evaluate_expectations(ledger, norm, gate, decision_at="2026-12-25")
    assert ev.regime_label == "VALUE_TRAP"


def test_expectations_thin_mos_does_not_get_high_conviction_mos() -> None:
    """HIGH_CONVICTION_MOS requires MoS >= 15% and conservative WACC+100bp EPV > price."""
    from equity_valuation_risk.core.ledger import AccountingArchetype, FinancialPeriod, MarketSnapshot
    from equity_valuation_risk.core.verdict import GateAction, GateResult, NormalizedFinancials

    # At wacc=0.09, clean_nopat=90, net_debt=0, shares=100 -> epv_base=10.0, epv_high(wacc=0.10)=9.0.
    # Price=9.5 gives MoS=+5% (<15%) and epv_high(9.0) <= price(9.5) -> must NOT be HIGH_CONVICTION_MOS.
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000036",
        symbol="000036.SZ",
        name="华联控股",
        as_of="2026-12-25",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                revenue=1000.0,
                operating_profit=120.0,
                net_profit_parent=90.0,
                ocf=100.0,
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-25",
            price=9.5,
            shares_outstanding=100.0,
            market_cap=950.0,
            pe_ttm=20.0,
            pb=2.0,
            risk_free_rate_10y=0.025,
        ),
    )
    norm = NormalizedFinancials(
        clean_unrestricted_cash=100.0,
        clean_debt=0.0,
        clean_net_debt=0.0,
        clean_tangible_equity=800.0,
        clean_nopat=90.0,
        clean_fcf=95.0,
        clean_invested_capital=1000.0,
        clean_roic=0.10,
        maintenance_capex=10.0,
        adjustments=[],
        archetype_supported=True,
    )
    gate = GateResult(
        action=GateAction.PASS,
        max_weight_cap=0.10,
        fragility_score=10.0,
        band="LOW",
        veto_reasons=[],
        warnings=[],
        triggered_rules=[],
        combo_triggers=[],
    )
    ev = evaluate_expectations(ledger, norm, gate, decision_at="2026-12-25")
    assert ev.regime_label != "HIGH_CONVICTION_MOS"


def test_tushare_top10_filters_hkscc_nominees_from_controller_stability_gap() -> None:
    """Nominee depository accounts (HKSCC / 香港中央结算) must not distort controller_stability_gap."""
    provider = TushareProvider(token="dummy")

    def fake_safe_query(endpoint: str, params: dict[str, Any], warnings: list[str], missing: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        if endpoint == "stock_basic":
            return [{"ts_code": "601919.SH", "name": "中远海控", "industry": "水运"}]
        if endpoint == "income":
            return [{"ann_date": "20260331", "end_date": "20251231", "update_flag": "1", "revenue": 200e9, "operate_profit": 40e9, "n_income_attr_p": 30e9}]
        if endpoint == "balancesheet":
            return [{"ann_date": "20260331", "end_date": "20251231", "update_flag": "1", "total_assets": 400e9, "total_liab": 180e9, "total_hldr_eqy_exc_min_int": 200e9, "money_cap": 100e9}]
        if endpoint == "cashflow":
            return [{"ann_date": "20260331", "end_date": "20251231", "update_flag": "1", "n_cashflow_act": 45e9, "c_pay_acq_const_fiolta": 10e9}]
        if endpoint == "daily_basic":
            return [{"trade_date": "20261224", "close": 15.0, "total_share": 1600000.0, "total_mv": 24000000.0, "pe_ttm": 8.0, "pb": 1.1}]
        if endpoint == "top10_holders":
            return [
                {"ann_date": "20261028", "end_date": "20260930", "holder_name": "中国远洋海运集团有限公司", "hold_ratio": 42.0, "holder_type": "国有法人"},
                {"ann_date": "20261028", "end_date": "20260930", "holder_name": "HKSCC NOMINEES LIMITED", "hold_ratio": 21.0, "holder_type": "境外法人"},
                {"ann_date": "20261028", "end_date": "20260930", "holder_name": "香港中央结算有限公司", "hold_ratio": 5.5, "holder_type": "境外法人"},
                {"ann_date": "20261028", "end_date": "20260930", "holder_name": "中国证券金融股份有限公司", "hold_ratio": 2.0, "holder_type": "国有法人"},
            ]
        return []

    provider._safe_query = fake_safe_query  # type: ignore[method-assign]
    res = provider.fetch_ledger("601919.SH", as_of="2026-12-25")
    gov = (res.get("governance") or {})
    # Without filtering nominees, gap would be (42 - 21) / 100 = 0.21; with filtering, (42 - 2) / 100 = 0.40
    assert gov.get("controller_stability_gap") == pytest.approx(0.40, abs=1e-4)


def test_seven_track_rejects_extreme_pe_and_negative_roic() -> None:
    """Track F & K must reject extreme PE > 200x, and Track K must reject negative ROIC."""
    from equity_valuation_risk.deep_research.seven_track_screener import (
        SevenTrackCandidateInput,
        SevenTrackConfig,
        _eval_track_f,
        _eval_track_k,
    )

    cfg = SevenTrackConfig.with_turnaround()
    f_extreme_pe = SevenTrackCandidateInput(
        ticker="688001.SH",
        name="极高PE科技",
        evr_gate="PASS",
        parent_equity=1e9,
        debt_ratio=0.20,
        goodwill_to_equity=0.05,
        net_cash=3e8,
        rd_ratio_pct=20.0,
        gross_margin_pct=60.0,
        gross_margin_chg_pp=1.0,
        rev_yoy_pct=25.0,
        ps_ttm=8.0,
        pe_ttm=250.0,
    )
    assert _eval_track_f(f_extreme_pe, cfg) is None

    k_neg_roic = SevenTrackCandidateInput(
        ticker="600111.SH",
        name="负ROIC周期",
        evr_gate="PASS",
        parent_equity=2e9,
        debt_ratio=0.45,
        goodwill_to_equity=0.05,
        pb=1.1,
        pb_pct_5y=0.20,
        ocf=3e8,
        net_cash=2e8,
        gross_margin_chg_pp=3.0,
        q_dedt_yoy_pct=30.0,
        dedt_yoy_pct=20.0,
        rev_yoy_pct=10.0,
        pe_ttm=25.0,
        roic_pct=-2.5,
    )
    assert _eval_track_k(k_neg_roic, cfg) is None


def test_golden_qdata_root_selects_portable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve the auto chain and read a fixture close without relying on a local index."""
    pytest.importorskip("qdata")
    import pandas as pd
    from qdata.ingestion import IngestionService
    from equity_valuation_risk.providers.factory import build_ledger_provider

    raw, _ = _load_golden("600519.SH")
    market = raw["market_data"]
    day = market["as_of"]
    service = IngestionService(tmp_path)
    service.register_contracts()
    version = service.materializer.materialize(
        "stock_daily",
        day[:4],
        pd.DataFrame(
            [
                {
                    "symbol": raw["symbol"],
                    "date": pd.Timestamp(day),
                    "close": market["price"],
                    "adjust": "none",
                }
            ]
        ),
    )
    sid = service.catalog.create_snapshot(
        [
            {
                "dataset": "stock_daily",
                "partition_value": day[:4],
                "version_id": version["version_id"],
                "path": version["path"],
            }
        ]
    )
    (tmp_path / "catalog").rename(tmp_path / "offline-catalog")
    monkeypatch.delenv("EVR_QDATA_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("QDATA_SNAPSHOT_DIR", raising=False)
    monkeypatch.setenv("QDATA_ROOT", str(tmp_path))
    _, chain = build_ledger_provider("auto", tushare_token="")
    assert chain == "qdata+eastmoney"
    provider, _ = build_ledger_provider("qdata")
    ledger = provider.fetch_ledger(raw["symbol"], as_of=day)
    assert ledger["provenance"]["snapshot_id"] == sid
    assert ledger["market_data"]["price"] == pytest.approx(market["price"])
    assert not (tmp_path / "catalog").exists()
    # A pointer to a missing manifest must invalidate even a previously opened client.
    (tmp_path / "snapshots" / "CURRENT").write_text("snap_missing\n", encoding="utf-8")
    assert not provider.is_available
    assert not provider.is_available
    _, fallback = build_ledger_provider("auto", tushare_token="")
    assert fallback == "eastmoney"
