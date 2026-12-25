"""Offline unit tests for TushareProvider and doctor.py Tushare primary readiness."""

from __future__ import annotations

from typing import Any

import pytest

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.providers.doctor import run_provider_doctor
from equity_valuation_risk.providers.protocol import DataProvider
from equity_valuation_risk.providers.tushare_provider import TushareProvider


def _ts_table(fields: list[str], items: list[list[Any]]) -> dict[str, Any]:
    return {"code": 0, "msg": "", "data": {"fields": fields, "items": items}}


def _mock_tushare_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    del url
    api = payload["api_name"]
    if api == "stock_basic":
        return _ts_table(["ts_code", "name", "industry"], [["600519.SH", "贵州茅台", "白酒"]])
    if api == "income":
        return _ts_table(
            ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "revenue", "operate_profit", "n_income_attr_p", "fv_value_chg_gain", "rd_exp"],
            [
                # Original 2024FY
                ["600519.SH", "20250402", "20250402", "20241231", "1", "0", 1700.0, 1100.0, 860.0, 0.0, 20.0],
                # Restated 2024FY (visible before as_of=2025-05-01)
                ["600519.SH", "20250415", "20250402", "20241231", "1", "1", 1700.0, 1080.0, 850.0, 0.0, 20.0],
                # Future 2025Q1 disclosed AFTER as_of=2025-05-01 -> MUST be filtered out by PIT
                ["600519.SH", "20250510", "20250510", "20250331", "1", "1", 500.0, 320.0, 250.0, 0.0, 5.0],
            ],
        )
    if api == "balancesheet":
        return _ts_table(
            ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "money_cap", "st_borr", "lt_borr", "accounts_receiv", "inventories", "goodwill", "total_assets", "total_liab", "total_hldr_eqy_exc_min_int"],
            [
                ["600519.SH", "20250402", "20250402", "20241231", "1", "0", 1800.0, 0.0, 0.0, 5.0, 450.0, 0.0, 2900.0, 500.0, 2300.0],
                ["600519.SH", "20250415", "20250402", "20241231", "1", "1", 1800.0, 0.0, 0.0, 5.0, 450.0, 0.0, 2900.0, 510.0, 2290.0],
            ],
        )
    if api == "cashflow":
        return _ts_table(
            ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "n_cashflow_act", "c_pay_acq_const_fiolta", "depr_fa_coga_dpba", "c_cash_equ_end_period"],
            [
                ["600519.SH", "20250402", "20250402", "20241231", "1", "1", 920.0, 60.0, 45.0, 1750.0],
            ],
        )
    if api == "fina_indicator":
        return _ts_table(
            ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "extra_item"],
            [
                ["600519.SH", "20250402", "20241231", "1", 848.0, 2.0],
            ],
        )
    if api == "fina_audit":
        return _ts_table(
            ["ts_code", "ann_date", "end_date", "audit_result", "audit_agency"],
            [
                ["600519.SH", "20240402", "20231231", "标准无保留意见", "天职国际"],
                ["600519.SH", "20250402", "20241231", "标准无保留意见", "中审众环"],
            ],
        )
    if api == "daily_basic":
        return _ts_table(
            ["ts_code", "trade_date", "close", "total_share", "total_mv", "circ_mv", "pe_ttm", "pb", "ps_ttm"],
            [
                ["600519.SH", "20250430", 1500.0, 125620.0, 188430000.0, 188430000.0, 22.0, 8.2, 11.1],
            ],
        )
    if api == "pledge_stat":
        return {"code": 40203, "msg": "抱歉，您没有访问该接口的权限"}
    if api == "dividend":
        return _ts_table(
            ["end_date", "ann_date", "ex_date", "div_proc", "cash_div_tax", "stk_div"],
            [["20241231", "20250402", "20250620", "实施", 27.62, 0.0]],
        )
    if api == "repurchase":
        return _ts_table(
            ["ann_date", "end_date", "proc", "amount", "vol"],
            [["20250301", "20250430", "实施", 3000000000.0, 2000000.0]],
        )
    if api == "fina_mainbz":
        return _ts_table(
            ["end_date", "bz_item", "bz_sales", "bz_cost", "bz_profit"],
            [["20241231", "茅台酒", 1450.0, 100.0, 1350.0]],
        )
    return _ts_table([], [])


def test_tushare_provider_fetch_ledger_pit_restatement_and_graceful_degradation() -> None:
    provider = TushareProvider(token="dummy", post_json_fn=_mock_tushare_post)
    assert isinstance(provider, DataProvider)
    assert provider.is_available is True

    raw = provider.fetch_ledger("600519", as_of="2025-05-01")
    assert raw["symbol"] == "600519.SH"
    assert raw["provider"] == "tushare"
    assert len(raw["periods"]) == 1  # Future 2025Q1 filtered out by PIT
    p0 = raw["periods"][0]
    assert p0["report_period"] == "2024FY"
    assert p0["operating_profit"] == pytest.approx(1080.0)
    assert p0["restatement_net_profit_diff"] == pytest.approx(-10.0)
    assert p0["restatement_equity_diff"] == pytest.approx(-10.0)
    assert p0["audit_opinion"] == "STANDARD_UNQUALIFIED"
    assert raw["governance"]["auditor_changed_recently"] is True
    assert "pledge_stat" in raw["provenance"]["missing_endpoints"]
    assert raw["market_data"]["shares_outstanding"] == pytest.approx(125620.0 * 1e4)

    # End-to-end compatibility with CanonicalFinancialLedger and evaluate_ledger
    canonical = CanonicalFinancialLedger.from_dict(raw)
    verdict = evaluate_ledger(canonical, decision_at="2025-05-01")
    assert verdict.normalized.clean_nopat > 0.0
    assert verdict.expectations.clean_epv_per_share is not None

    # Helper endpoints
    divs = provider.fetch_dividend_records("600519", as_of="2025-05-01")
    assert len(divs) == 1 and divs[0]["div_proc"] == "实施"
    reps = provider.fetch_repurchase_records("600519", as_of="2025-05-01")
    assert len(reps) == 1 and reps[0]["proc"] == "实施"
    segs = provider.fetch_main_business_segments("600519", as_of="2025-05-01")
    assert len(segs) == 1 and segs[0]["bz_item"] == "茅台酒"


def test_doctor_recognizes_tushare_as_primary_without_lixinger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIXINGER_TOKEN", "")
    monkeypatch.setenv("TUSHARE_TOKEN", "ts_dummy_token")
    report = run_provider_doctor(check_network=False)
    assert report.primary_ready is True
    by_name = {p.name: p for p in report.providers}
    assert by_name["tushare"].configured is True
    assert by_name["lixinger"].configured is False


def test_tushare_rate_limit_retries_and_permission_fails_fast() -> None:
    from equity_valuation_risk.providers.tushare_provider import TushareAPIError

    sleeps: list[float] = []
    attempts = {"rl": 0, "perm": 0}

    def _post_rate_limit(_url: str, _payload: dict[str, object]) -> dict[str, object]:
        attempts["rl"] += 1
        if attempts["rl"] < 3:
            return {"code": 40203, "msg": "抱歉，您每分钟最多访问该接口20次"}
        return _ts_table(["ts_code"], [["600519.SH"]])

    tp_rl = TushareProvider(
        token="dummy",
        post_json_fn=_post_rate_limit,
        rate_limit_retries=3,
        rate_limit_backoff=2.0,
        sleep_fn=sleeps.append,
    )
    rows = tp_rl.query_table("daily_basic", {"trade_date": "20261224"})
    assert len(rows) == 1
    assert attempts["rl"] == 3
    assert sleeps == [2.0, 4.0]

    perm_sleeps: list[float] = []

    def _post_perm(_url: str, _payload: dict[str, object]) -> dict[str, object]:
        attempts["perm"] += 1
        return {"code": 40203, "msg": "抱歉，您没有访问该接口的权限，请升级积分"}

    tp_perm = TushareProvider(
        token="dummy",
        post_json_fn=_post_perm,
        rate_limit_retries=3,
        rate_limit_backoff=15.0,
        sleep_fn=perm_sleeps.append,
    )
    with pytest.raises(TushareAPIError, match="权限"):
        tp_perm.query_table("income_vip", {"period": "20260930"})
    assert attempts["perm"] == 1
    assert perm_sleeps == []

