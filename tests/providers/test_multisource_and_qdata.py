"""Tests for multi-source quote/F10 fallback, real QDataProvider, and CompositeProvider."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.providers import (
    CompositeProvider,
    EastMoneyProvider,
    QDataProvider,
    RateLimiter,
    build_ledger_provider,
)


def _sample_tencent_qt(price: str = "11.22", mcap_yi: str = "222.43") -> str:
    fields = [""] * 55
    fields[1] = "山煤国际"
    fields[2] = "600546"
    fields[3] = price
    fields[4] = "11.19"
    fields[30] = "20261223161449"
    fields[38] = "0.78"
    fields[39] = "13.52"
    fields[44] = mcap_yi
    fields[45] = mcap_yi
    fields[46] = "1.30"
    return f'v_sh600546="{"~".join(fields)}";'


def test_eastmoney_quote_falls_back_to_tencent_then_sina() -> None:
    def _mock_json_502(url: str, params: dict[str, Any] | None) -> Any:
        if "push2.eastmoney.com" in url:
            raise RuntimeError("HTTP 502 Bad Gateway")
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "山煤国际", "EM2016": "煤炭行业"}]}
        return {"result": {"data": []}}

    # 1) push2 502 -> Tencent quote succeeds
    def _mock_text_tencent(url: str, headers: dict[str, str] | None) -> str:
        if "qt.gtimg.cn" in url:
            return _sample_tencent_qt()
        return ""

    em = EastMoneyProvider(
        get_json_fn=_mock_json_502,
        get_text_fn=_mock_text_tencent,
        rate_limiter=RateLimiter(1000.0),
    )
    ledger = em.fetch_ledger("600546.SH", "2026-12-23")
    assert ledger["market_data"]["price"] == pytest.approx(11.22)
    assert ledger["market_data"]["market_cap"] == pytest.approx(222.43e8)
    assert ledger["market_data"]["pe_ttm"] == pytest.approx(13.52)
    assert ledger["market_data"]["pb"] == pytest.approx(1.30)
    assert ledger["provenance"]["quote_source"] == "tencent"
    assert "tencent_quote" in ledger["data_sources"]

    # 2) push2 502 + Tencent fail -> Sina quote succeeds
    def _mock_text_sina(url: str, headers: dict[str, str] | None) -> str:
        if "qt.gtimg.cn" in url:
            raise RuntimeError("tencent timeout")
        if "hq.sinajs.cn" in url:
            return 'var hq_str_sh600546="山煤国际,11.210,11.190,11.220,11.380,11.190";'
        return ""

    em_sina = EastMoneyProvider(
        get_json_fn=_mock_json_502,
        get_text_fn=_mock_text_sina,
        rate_limiter=RateLimiter(1000.0),
    )
    ledger_sina = em_sina.fetch_ledger("600546.SH", "2026-12-23")
    assert ledger_sina["market_data"]["price"] == pytest.approx(11.22)
    assert ledger_sina["provenance"]["quote_source"] == "sina"
    assert "sina_quote" in ledger_sina["data_sources"]


def test_eastmoney_financials_fall_back_to_sina_f10() -> None:
    def _mock_json_all_fail(url: str, params: dict[str, Any] | None) -> Any:
        raise RuntimeError("EastMoney outage")

    inc_tsv = (
        "报表日期\t20251231\n"
        "单位\t元\n"
        "一、营业总收入\t30000000000\n"
        "三、营业利润\t5000000000\n"
        "归属于母公司所有者的净利润\t3200000000\n"
    )
    bal_tsv = (
        "报表日期\t20251231\n"
        "单位\t元\n"
        "货币资金\t7500000000\n"
        "一年内到期的非流动负债\t1550000000\n"
        "资产总计\t40000000000\n"
        "负债合计\t20000000000\n"
        "归属于母公司股东权益合计\t17000000000\n"
    )
    cf_tsv = (
        "报表日期\t20251231\n"
        "单位\t元\n"
        "经营活动产生的现金流量净额\t4800000000\n"
        "购建固定资产、无形资产和其他长期资产所支付的现金\t1000000000\n"
        "六、期末现金及现金等价物余额\t4750000000\n"
    )

    def _mock_text(url: str, headers: dict[str, str] | None) -> str:
        if "qt.gtimg.cn" in url:
            return _sample_tencent_qt()
        if "vDOWN_ProfitStatement" in url:
            return inc_tsv
        if "vDOWN_BalanceSheet" in url:
            return bal_tsv
        if "vDOWN_CashFlow" in url:
            return cf_tsv
        return ""

    em = EastMoneyProvider(
        get_json_fn=_mock_json_all_fail,
        get_text_fn=_mock_text,
        rate_limiter=RateLimiter(1000.0),
    )
    ledger = em.fetch_ledger("600546.SH", "2026-12-23")
    assert "sina_f10" in ledger["data_sources"]
    assert len(ledger["periods"]) == 1
    p = ledger["periods"][0]
    assert p["revenue"] == pytest.approx(30e9)
    assert p["noncurrent_liab_1y"] == pytest.approx(1.55e9)
    assert p["cash_and_equivalents_end"] == pytest.approx(4.75e9)
    canonical = CanonicalFinancialLedger.from_dict(ledger)
    assert canonical.market_data.price == pytest.approx(11.22)


def test_qdata_provider_end_to_end_and_composite_enrichment(tmp_path: Path) -> None:
    qdata = pytest.importorskip("qdata")
    del qdata
    import pandas as pd
    from qdata.ingestion import IngestionService
    from qdata.providers import FrameProvider, ProviderBinding, ProviderRegistry

    inc_df = pd.DataFrame(
        [
            {
                "symbol": "600546.SH",
                "report_date": date(2025, 12, 31),
                "pub_date": date(2026, 4, 20),
                "report_type": "1",
                "total_revenue": 300e8,
                "operating_revenue": 300e8,
                "operating_profit": 50e8,
                "net_profit": 35e8,
                "net_profit_parent": 32e8,
                "net_profit_cut": 31e8,
                "interest_income": 1.2e8,
                "interest_expense": 2.5e8,
                "_source": "test.em",
            }
        ]
    )
    bal_df = pd.DataFrame(
        [
            {
                "symbol": "600546.SH",
                "report_date": date(2025, 12, 31),
                "pub_date": date(2026, 4, 20),
                "report_type": "1",
                "cash_equivalents": 75e8,
                "short_term_loan": 0.0,
                "noncurrent_liab_1y": 15.5e8,
                "long_term_debt": 48.5e8,
                "other_receivables": 2.2e8,
                "notes_payable": 4.0e8,
                "total_assets": 400e8,
                "total_liabilities": 200e8,
                "equity_parent": 170e8,
                "_source": "test.em",
            }
        ]
    )
    cf_df = pd.DataFrame(
        [
            {
                "symbol": "600546.SH",
                "report_date": date(2025, 12, 31),
                "pub_date": date(2026, 4, 20),
                "report_type": "1",
                "operating_cf": 48e8,
                "capex": 10e8,
                "cash_and_equivalents_end": 47.5e8,
                "cash_dividend_paid": 12e8,
                "_source": "test.em",
            }
        ]
    )
    daily_df = pd.DataFrame(
        [
            {
                "symbol": "600546.SH",
                "date": date(2026, 12, 23),
                "open": 11.21,
                "high": 11.38,
                "low": 11.19,
                "close": 11.22,
                "volume": 15425600.0,
                "adjust": "none",
                "_source": "test.tc",
            }
        ]
    )
    val_df = pd.DataFrame(
        [
            {
                "symbol": "600546.SH",
                "date": date(2026, 12, 23),
                "pub_date": date(2026, 12, 23),
                "pe_ttm": 13.52,
                "pb_ratio": 1.30,
                "market_cap": 222.43e8,
                "circulating_market_cap": 222.43e8,
                "_source": "test.tc",
            }
        ]
    )

    reg = ProviderRegistry()
    bindings: list[ProviderBinding] = []
    for ds, df, pv in [
        ("financial_income", inc_df, "2025-12-31"),
        ("financial_balance", bal_df, "2025-12-31"),
        ("financial_cashflow", cf_df, "2025-12-31"),
        ("stock_daily", daily_df, "2026-12-23"),
        ("stock_valuation", val_df, "2026-12-23"),
    ]:
        b = ProviderBinding(
            source_id=f"test.{ds}",
            provider_family="test",
            upstream="test",
            endpoint=ds,
            dataset=ds,
            role="authoritative",
            priority=10,
        )
        bindings.append(b)
        reg.register(b.source_id, FrameProvider(b, {pv: df}))

    svc = IngestionService(tmp_path, providers=reg)
    svc.register_contracts()
    svc.register_bindings(bindings)
    plan_fin = svc.plan(
        ["financial_income", "financial_balance", "financial_cashflow"],
        start=date(2025, 12, 31),
        end=date(2025, 12, 31),
        mode="full",
    )
    r1 = svc.run(plan_fin)
    assert r1.snapshot_id is not None

    plan_mkt = svc.plan(
        ["stock_daily", "stock_valuation"],
        start=date(2026, 12, 23),
        end=date(2026, 12, 23),
        mode="full",
    )
    r2 = svc.run(plan_mkt)
    assert r2.snapshot_id is not None

    # Verify the original local catalog path, then restore only portable files.
    assert QDataProvider(snapshot_dir=tmp_path).is_available

    (tmp_path / "catalog").rename(tmp_path / "offline-catalog")
    qd, _ = build_ledger_provider("qdata", qdata_snapshot_dir=tmp_path)
    assert qd.is_available is True
    assert QDataProvider(snapshot_dir=tmp_path / "snapshots").is_available
    pinned, _ = build_ledger_provider(
        "qdata", qdata_snapshot_dir=tmp_path / "snapshots", qdata_snapshot_id=r1.snapshot_id
    )
    assert pinned.is_available
    assert pinned.fetch_ledger("600546.SH", as_of="2026-12-23")["provenance"]["snapshot_id"] == r1.snapshot_id
    missing = QDataProvider(snapshot_dir=tmp_path, snapshot_id="snap_missing")
    assert not missing.is_available
    assert not missing.is_available  # A cached client must not change this result.

    # Strict PIT: before pub_date 2026-04-20, 2025-12-31 report must NOT leak
    ledger_early = qd.fetch_ledger("600546.SH", as_of="2026-04-15")
    assert ledger_early["periods"] == []

    # After pub_date: full fields + market snapshot present
    ledger = qd.fetch_ledger("600546.SH", as_of="2026-12-23")
    assert len(ledger["periods"]) == 1
    p = ledger["periods"][0]
    assert p["revenue"] == pytest.approx(300e8)
    assert p["interest_income"] == pytest.approx(1.2e8)
    assert p["noncurrent_liab_1y"] == pytest.approx(15.5e8)
    assert p["other_receivables"] == pytest.approx(2.2e8)
    assert p["notes_payable"] == pytest.approx(4.0e8)
    assert p["cash_and_equivalents_end"] == pytest.approx(47.5e8)
    assert p["cash_dividend_paid"] == pytest.approx(12e8)
    assert ledger["market_data"]["price"] == pytest.approx(11.22)
    assert ledger["market_data"]["market_cap"] == pytest.approx(222.43e8)
    assert ledger["provenance"]["provider"] == "qdata"
    assert ledger["provenance"]["snapshot_id"] == r2.snapshot_id

    # CompositeProvider enriches governance from fallback while preserving qdata financials
    class _FakeGovFallback:
        is_available = True

        def fetch_ledger(self, symbol: str, as_of: str, lookback_years: int = 5) -> dict[str, Any]:
            return {
                "name": "山煤国际",
                "archetype": "CYCLICAL_COMMODITY",
                "governance": {"lockup_unlock_90d_pct": 0.0, "is_st": False},
                "market_data": {"price": 11.22},
                "data_sources": ["eastmoney"],
            }

    comp = CompositeProvider(primary=qd, fallback=_FakeGovFallback(), enrich_governance=True)
    merged = comp.fetch_ledger("600546.SH", as_of="2026-12-23")
    assert merged["name"] == "山煤国际"
    assert merged["governance"]["is_st"] is False
    assert "qdata" in merged["data_sources"]
    assert "eastmoney" in merged["data_sources"]


def test_b4_historical_as_of_prefers_pit_kline_and_bse_prefix() -> None:
    from equity_valuation_risk.providers.eastmoney_provider import _market_prefix

    assert _market_prefix("920001") == "bj"
    assert _market_prefix("830001") == "bj"
    assert _market_prefix("600519") == "sh"
    assert _market_prefix("000001") == "sz"

    def _mock_json(url: str, params: dict[str, Any] | None) -> Any:
        if "fqkline" in url:
            return {"data": {"sh600546": {"day": [["2024-06-28", "12.00", "12.50", "12.60", "11.90", "100"]]}}}
        if "CapitalStockStructure" in url:
            return {"gbgc": [{"END_DATE": "2024-06-20", "TOTAL_SHARES": 2_000_000_000}]}
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "山煤国际", "EM2016": "煤炭行业"}]}
        if "push2.eastmoney.com" in url:
            raise AssertionError("Historical as_of must not overwrite PIT kline close with live push2 quote")
        return {"result": {"data": []}}

    def _mock_text(url: str, headers: dict[str, str] | None) -> str:
        if "qt.gtimg.cn" in url or "hq.sinajs.cn" in url:
            raise AssertionError("Historical as_of with PIT close+shares+name must not fetch live quote")
        return ""

    em = EastMoneyProvider(
        get_json_fn=_mock_json,
        get_text_fn=_mock_text,
        rate_limiter=RateLimiter(1000.0),
    )
    ledger = em.fetch_ledger("600546.SH", "2024-06-28")
    assert ledger["market_data"]["price"] == pytest.approx(12.50)
    assert ledger["market_data"]["shares_outstanding"] == pytest.approx(2_000_000_000)
    assert ledger["market_data"]["market_cap"] == pytest.approx(25_000_000_000)


def test_b5_sina_f10_statutory_deadline_and_unit_scaling() -> None:
    inc_tsv = (
        "报表日期\t20251231\n"
        "单位\t亿元\n"
        "一、营业总收入\t300\n"
        "三、营业利润\t50\n"
        "归属于母公司所有者的净利润\t32\n"
    )
    em = EastMoneyProvider(
        get_json_fn=lambda url, params: {"result": {"data": []}},
        get_text_fn=lambda url, headers: inc_tsv if "vDOWN_ProfitStatement" in url else "",
        rate_limiter=RateLimiter(1000.0),
    )
    rows = em._fetch_sina_f10_rows(
        "600546",
        "vDOWN_ProfitStatement",
        {"TOTAL_OPERATE_INCOME": ("一、营业总收入",), "EPS": ("每股收益",)},
        4,
        [],
    )
    assert len(rows) == 1
    assert rows[0]["NOTICE_DATE"] == "2026-04-30"
    assert rows[0]["_pit_notice_date_estimated"] is True
    assert rows[0]["TOTAL_OPERATE_INCOME"] == pytest.approx(300e8)

    # Full fetch marks provenance flag and keeps 2025-12-31 hidden before 2026-04-30
    early = em.fetch_ledger("600546.SH", "2026-03-15")
    assert early["periods"] == []
    assert early["provenance"]["pit_notice_date_estimated"] is True

    after = em.fetch_ledger("600546.SH", "2026-05-01")
    assert len(after["periods"]) == 1
    assert after["periods"][0]["published_date"] == "2026-04-30"


def test_b6_b7_qdata_restatement_merge_nan_safe_and_fail_closed_pit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeClient:
        resolved_snapshot_id = "snap-test"

    qd = QDataProvider(client=_FakeClient())

    def _fake_fetch_table(client: Any, dataset: str, **kwargs: Any) -> list[dict[str, Any]]:
        if dataset == "financial_income":
            return [
                {
                    "report_date": "2025-12-31",
                    "pub_date": "2026-04-28",
                    "total_revenue": 120.0,
                    "operating_profit": float("nan"),
                },
                {
                    "report_date": "2025-12-31",
                    "pub_date": "2026-04-01",
                    "total_revenue": 100.0,
                    "operating_profit": 25.0,
                },
            ]
        return []

    monkeypatch.setattr(qd, "_fetch_table", _fake_fetch_table)
    # B-7: missing both pub_date and period_end fails closed
    assert qd._keep_pit("", "", "2026-12-23") is False
    # B-7: missing pub_date uses statutory filing deadline (2025-12-31 -> 2026-04-30)
    assert qd._keep_pit("", "2025-12-31", "2026-04-29") is False
    assert qd._keep_pit("", "2025-12-31", "2026-04-30") is True

    # B-6: later pub_date overwrites earlier value while NaN does NOT clobber valid earlier value
    ledger = qd.fetch_ledger("600546.SH", as_of="2026-05-01")
    assert len(ledger["periods"]) == 1
    p = ledger["periods"][0]
    assert p["revenue"] == pytest.approx(120.0)
    assert p["operating_profit"] == pytest.approx(25.0)
    assert p["published_date"] == "2026-04-28"


def test_p1_composite_offline_no_fallback_and_rejects_live_leak_for_historical_as_of() -> None:
    class _CompletePrimary:
        is_available = True

        def fetch_ledger(self, symbol: str, as_of: str, lookback_years: int = 5) -> dict[str, Any]:
            return {
                "symbol": symbol,
                "code": "600546",
                "name": "600546",
                "periods": [{"report_period": "2023-12-31", "revenue": 100.0}],
                "governance": {},
                "market_data": {"as_of": as_of, "price": 12.50},
                "data_sources": ["qdata"],
                "provenance": {"warnings": []},
            }

    class _ExplodingFallback:
        is_available = True

        def fetch_ledger(self, symbol: str, as_of: str, lookback_years: int = 5) -> dict[str, Any]:
            raise AssertionError("Fallback must not be called when primary has periods + price")

    comp_offline = CompositeProvider(primary=_CompletePrimary(), fallback=_ExplodingFallback())
    out_offline = comp_offline.fetch_ledger("600546.SH", as_of="2024-06-28")
    assert out_offline["market_data"]["price"] == pytest.approx(12.50)

    class _NoPricePrimary:
        is_available = True

        def fetch_ledger(self, symbol: str, as_of: str, lookback_years: int = 5) -> dict[str, Any]:
            return {
                "symbol": symbol,
                "code": "600546",
                "name": "600546",
                "periods": [{"report_period": "2023-12-31", "revenue": 100.0}],
                "governance": {},
                "market_data": {"as_of": as_of, "price": 0.0},
                "data_sources": ["qdata"],
                "provenance": {"warnings": []},
            }

    class _LiveLeakFallback:
        is_available = True

        def fetch_ledger(self, symbol: str, as_of: str, lookback_years: int = 5) -> dict[str, Any]:
            return {
                "symbol": symbol,
                "market_data": {"as_of": "2026-12-25", "price": 99.99},
                "provenance": {
                    "warnings": [
                        "eastmoney:push2 quote reflects latest market snapshot rather than historical as_of price"
                    ]
                },
                "data_sources": ["eastmoney"],
            }

    comp_guard = CompositeProvider(primary=_NoPricePrimary(), fallback=_LiveLeakFallback())
    out_guard = comp_guard.fetch_ledger("600546.SH", as_of="2024-06-28")
    assert out_guard["market_data"]["price"] == pytest.approx(0.0)
    assert any("rejected live/future fallback" in w for w in out_guard["provenance"]["warnings"])


def test_p1_qdata_bare_6digit_symbol_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from importlib.util import find_spec
    from types import SimpleNamespace

    import pandas as pd

    # The injected client consumes only query attributes. Exercise the same
    # fallback assertions in standalone EVR CI and with the optional real SDK.
    if find_spec("qdata") is None:
        monkeypatch.setitem(sys.modules, "qdata.api", SimpleNamespace(DataQuery=SimpleNamespace))

    queried: list[tuple[str, tuple[str, ...]]] = []

    class _BareCodeClient:
        resolved_snapshot_id = "snap-bare"

        def query(self, q: Any) -> Any:
            queried.append((q.dataset, tuple(q.instruments)))
            if q.dataset == "financial_income" and tuple(q.instruments) == ("600546",):
                df = pd.DataFrame(
                    [
                        {
                            "report_date": "2025-12-31",
                            "pub_date": "2026-04-20",
                            "total_revenue": 250e8,
                        }
                    ]
                )
                return type("Res", (), {"data": df})()
            return type("Res", (), {"data": pd.DataFrame()})()

    qd = QDataProvider(client=_BareCodeClient())
    ledger = qd.fetch_ledger("600546.SH", as_of="2026-05-01")
    assert len(ledger["periods"]) == 1
    assert ledger["periods"][0]["revenue"] == pytest.approx(250e8)
    assert ("financial_income", ("600546.SH",)) in queried
    assert ("financial_income", ("600546",)) in queried


def test_p1_eastmoney_historical_pit_strips_live_pe_pb_float_mcap() -> None:
    def _mock_json(url: str, params: dict[str, Any] | None) -> Any:
        if "fqkline" in url:
            return {"data": {"sh600546": {"day": [["2024-06-28", "12.00", "12.50", "12.60", "11.90", "100"]]}}}
        if "CapitalStockStructure" in url:
            return {"gbgc": [{"END_DATE": "2024-06-20", "TOTAL_SHARES": 2_000_000_000}]}
        if "CompanySurvey" in url:
            return {"jbzl": []}
        if "push2.eastmoney.com" in url:
            return {
                "data": {
                    "f43": 9999,
                    "f58": "山煤国际",
                    "f84": 2_000_000_000,
                    "f116": 200_000_000_000,
                    "f117": 180_000_000_000,
                    "f162": 8888,
                    "f167": 555,
                }
            }
        return {"result": {"data": []}}

    em = EastMoneyProvider(
        get_json_fn=_mock_json,
        get_text_fn=lambda url, headers: "",
        rate_limiter=RateLimiter(1000.0),
    )
    ledger = em.fetch_ledger("600546.SH", "2024-06-28")
    assert ledger["name"] == "山煤国际"
    assert ledger["market_data"]["price"] == pytest.approx(12.50)
    assert ledger["market_data"]["market_cap"] == pytest.approx(25_000_000_000)
    assert ledger["market_data"]["float_market_cap"] == pytest.approx(0.0)
    assert ledger["market_data"]["pe_ttm"] is None
    assert ledger["market_data"]["pb"] is None
