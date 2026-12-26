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
