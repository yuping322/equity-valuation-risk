"""
Tests for v10 Free EastMoney Global Adapter (HK & US Equities).

Includes:
- Offline unit tests (symbol normalization, currency label parsing, FX conversion,
  annual date alignment, row scaling, and offline bundle -> DataBuilder -> Engine pipeline)
- Live universe fetcher smoke tests (HK & US)
- Live 10-stock end-to-end valuation smoke tests:
    HK: 00700 (Tencent), 09988 (Alibaba-W), 00941 (China Mobile), 03690 (Meituan-W), 00005 (HSBC)
    US: AAPL, MSFT, NVDA, GOOGL, BABA

Run with:
    PYTHONPATH=src:. pytest -q tests/valuation/test_global_hk_us_v10.py
"""

from __future__ import annotations

import os

import pytest

_LIVE_NETWORK_SKIP = pytest.mark.skipif(
    os.getenv("EVR_RUN_LIVE_TESTS") != "1",
    reason="Live EastMoney network test; set EVR_RUN_LIVE_TESTS=1 to run",
)

from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input, infer_industry_routing
from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import (
    EastMoneyGlobalAdapter,
    compute_fx_multiplier,
    normalize_hk_symbol,
    normalize_us_symbol,
    parse_currency_label,
)
from equity_valuation_risk.valuation.core.engine import run_valuation


# ===========================================================================
# 1. Offline Unit Tests
# ===========================================================================


class TestSymbolAndCurrencyHelpers:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("700", "00700"),
            ("00700", "00700"),
            ("00700.HK", "00700"),
            ("hk00700", "00700"),
            ("116.00700", "00700"),
            ("5.hk", "00005"),
            ("9988", "09988"),
        ],
    )
    def test_normalize_hk_symbol(self, raw: str, expected: str) -> None:
        assert normalize_hk_symbol(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("aapl", "AAPL"),
            ("AAPL.US", "AAPL"),
            ("AAPL.O", "AAPL"),
            ("BABA.N", "BABA"),
            ("105.MSFT", "MSFT"),
            ("106.BABA", "BABA"),
            ("BRK.B", "BRK_B"),
            ("brk-b", "BRK_B"),
        ],
    )
    def test_normalize_us_symbol(self, raw: str, expected: str) -> None:
        assert normalize_us_symbol(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("人民币", "CNY"),
            ("RMB", "CNY"),
            ("港元", "HKD"),
            ("港币", "HKD"),
            ("美元", "USD"),
            ("USD", "USD"),
            ("欧元", "EUR"),
            ("英镑", "GBP"),
        ],
    )
    def test_parse_currency_label(self, raw: str, expected: str) -> None:
        assert parse_currency_label(raw) == expected

    def test_fx_conversion_math(self) -> None:
        rates = {"USD_CNY": 6.70, "HKD_CNY": 0.855, "USD_HKD": 7.836, "EUR_USD": 1.08}
        assert compute_fx_multiplier("USD", "USD", rates) == 1.0
        assert compute_fx_multiplier("HKD", "HKD", rates) == 1.0
        # CNY -> HKD should be ~1.1696
        cny_to_hkd = compute_fx_multiplier("CNY", "HKD", rates)
        assert abs(cny_to_hkd - (1.0 / 0.855)) < 1e-4
        # CNY -> USD should be ~0.1493
        cny_to_usd = compute_fx_multiplier("CNY", "USD", rates)
        assert abs(cny_to_usd - (1.0 / 6.70)) < 1e-4
        # EUR -> USD should be 1.08
        assert abs(compute_fx_multiplier("EUR", "USD", rates) - 1.08) < 1e-4

    def test_assign_annual_dates_handles_non_december_fy(self) -> None:
        raw_rows = [
            {"report_date": "2024-09-28", "date": "2024-09-28", "revenue": 391e9},
            {"report_date": "2025-09-27", "date": "2025-09-27", "revenue": 420e9},
            {"report_date": "2026-09-26", "date": "2026-09-26", "revenue": 478e9},
        ]
        out = EastMoneyGlobalAdapter._assign_annual_dates(raw_rows)
        assert [r["date"] for r in out] == ["2024-12-31", "2025-12-31", "2026-12-31"]
        assert [r["report_date"] for r in out] == ["2024-09-28", "2025-09-27", "2026-09-26"]

    def test_scale_row_converts_only_monetary_fields(self) -> None:
        row = {
            "date": "2025-12-31",
            "report_date": "2025-12-31",
            "revenue": 1000.0,
            "net_income": 200.0,
            "cash": None,
        }
        scaled = EastMoneyGlobalAdapter._scale_row(row, 1.15)
        assert scaled["date"] == "2025-12-31"
        assert scaled["report_date"] == "2025-12-31"
        assert scaled["revenue"] == 1150.0
        assert scaled["net_income"] == 230.0
        assert scaled["cash"] is None


class TestOfflineBundleCompatibility:
    def test_offline_hk_bundle_runs_through_builder_and_engine(self) -> None:
        bundle = {
            "provider": "akshare",
            "symbol": "00700",
            "market": "HK",
            "currency": "HKD",
            "report_currency": "CNY",
            "fx_rate": 1.168,
            "profile": {
                "stockCode": "00700",
                "name": "腾讯控股",
                "total_shares": 9_100_000_000.0,
                "quote_pe_ttm": 12.0,
                "quote_pb": 2.2,
                "trading_currency": "HKD",
                "report_currency": "CNY",
                "fx_rate": 1.168,
            },
            "industry_name": "软件服务",
            "latest_candle": {"date": "2026-12-14", "close": 345.0},
            "fundamental_history": [],
            "fs_history": [
                {
                    "date": f"{yr}-12-31",
                    "report_date": f"{yr}-12-31",
                    "revenue": 700e9 * (1.08 ** i),
                    "cost_of_revenue": 320e9 * (1.08 ** i),
                    "ebit": 210e9 * (1.08 ** i),
                    "net_income": 190e9 * (1.08 ** i),
                    "income_tax": 38e9 * (1.08 ** i),
                    "cash": 350e9,
                    "short_term_debt": 40e9,
                    "noncurrent_liab_1year": None,
                    "long_term_debt": 200e9,
                    "bonds_payable": 100e9,
                    "lease_liabilities": 20e9,
                    "minority_interest": 80e9,
                    "book_value": 1_200e9,
                    "receivables": 50e9,
                    "inventory": 1e9,
                    "payables": 110e9,
                    "goodwill": 150e9,
                    "associate_investments": 300e9,
                    "operating_cash_flow": 250e9,
                    "capex": 40e9,
                    "da": 60e9,
                }
                for i, yr in enumerate(range(2021, 2026))
            ],
            "peers_raw": [],
            "risk_free_rate": 0.045,
        }
        inp = build_valuation_input(bundle)
        assert inp["meta"]["currency"] == "HKD"
        assert inp["market"]["trading_currency"] == "HKD"
        assert inp["market"]["current_price"] == 345.0
        res, md = run_valuation(inp)
        assert res["issues"]["errors"] == []
        tgt = res["market_outputs"]["target_price"]
        assert tgt is not None and 100.0 < tgt < 1000.0
        assert "00700" in md


# ===========================================================================
# 2. Live Universe & 10-Stock End-to-End Smoke Tests
# ===========================================================================

HK_STOCKS = ["00700", "09988", "00941", "03690", "00005"]
US_STOCKS = ["AAPL", "MSFT", "NVDA", "GOOGL", "BABA"]


@pytest.fixture(scope="module")
def live_adapter() -> EastMoneyGlobalAdapter:
    return EastMoneyGlobalAdapter()


@_LIVE_NETWORK_SKIP
class TestLiveUniverseFetcher:
    def test_fetch_universe_hk(self, live_adapter: EastMoneyGlobalAdapter) -> None:
        uni = live_adapter.fetch_universe(market="HK", limit=10)
        assert len(uni) >= 5
        symbols = {x["symbol"] for x in uni}
        assert all(len(s) == 5 and s.isdigit() for s in symbols)
        assert not any(s.startswith("8") for s in symbols)

    def test_fetch_universe_us(self, live_adapter: EastMoneyGlobalAdapter) -> None:
        uni = live_adapter.fetch_universe(market="US", limit=10)
        assert len(uni) >= 5
        assert all(x["market"] == "US" and x["symbol"] for x in uni)


@_LIVE_NETWORK_SKIP
class TestLiveEndToEndValuations:
    def test_live_10_stocks_hk_and_us(self, live_adapter: EastMoneyGlobalAdapter) -> None:
        results = {}
        for sym in HK_STOCKS:
            bundle = live_adapter.fetch_company_bundle(sym, market="HK", lookback_years=5, include_history=True)
            assert bundle["currency"] == "HKD"
            assert bundle["report_currency"] == "CNY"
            assert 1.05 <= bundle["fx_rate"] <= 1.35, f"Unexpected CNY->HKD FX rate: {bundle['fx_rate']}"
            assert len(bundle["fs_history"]) >= 4

            inp = build_valuation_input(bundle)
            res, _ = run_valuation(inp)
            assert res["issues"]["errors"] == [], f"Errors for {sym}: {res['issues']['errors']}"

            px = inp["market"]["current_price"]
            tgt = res["market_outputs"]["target_price"]
            assert px is not None and px > 1.0
            assert tgt is not None and tgt > 1.0
            # Guard against 10x/1000x currency or unit scaling bugs
            ratio = tgt / px
            assert 0.10 <= ratio <= 5.0, f"Unrealistic target/price ratio for {sym}: tgt={tgt}, px={px}"
            results[sym] = {"bundle": bundle, "inp": inp, "res": res}

        for sym in US_STOCKS:
            bundle = live_adapter.fetch_company_bundle(sym, market="US", lookback_years=5, include_history=True)
            assert bundle["currency"] == "USD"
            if sym == "BABA":
                assert bundle["report_currency"] == "CNY"
                assert 0.10 <= bundle["fx_rate"] <= 0.20, f"Unexpected CNY->USD FX rate for BABA: {bundle['fx_rate']}"
            else:
                assert bundle["report_currency"] == "USD"
                assert bundle["fx_rate"] == 1.0
            assert len(bundle["fs_history"]) >= 4

            inp = build_valuation_input(bundle)
            res, _ = run_valuation(inp)
            assert res["issues"]["errors"] == [], f"Errors for {sym}: {res['issues']['errors']}"

            px = inp["market"]["current_price"]
            tgt = res["market_outputs"]["target_price"]
            assert px is not None and px > 1.0
            assert tgt is not None and tgt > 1.0
            ratio = tgt / px
            assert 0.15 <= ratio <= 5.0, f"Unrealistic target/price ratio for {sym}: tgt={tgt}, px={px}"
            results[sym] = {"bundle": bundle, "inp": inp, "res": res}

        # Cross-listing FX parity check: Alibaba HK (09988, HKD) vs Alibaba US (BABA, USD)
        fx = live_adapter.fetch_fx_rates()
        usd_hkd = fx["USD_HKD"]
        rev_9988_hkd = results["09988"]["inp"]["financials"]["revenue"]
        rev_baba_usd = results["BABA"]["inp"]["financials"]["revenue"]
        assert rev_9988_hkd and rev_baba_usd
        rel_diff = abs((rev_baba_usd * usd_hkd) - rev_9988_hkd) / rev_9988_hkd
        assert rel_diff < 0.05, (
            f"Alibaba HK/US FX parity mismatch: 09988={rev_9988_hkd}M HKD vs "
            f"BABA={rev_baba_usd}M USD * {usd_hkd} = {rev_baba_usd * usd_hkd}M HKD"
        )


# ===========================================================================
# 3. v10 Stress-Test Regression Tests (5 Bug Fixes)
# ===========================================================================


class TestV10StressTestUnitRegressions:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("丹麦克朗", "DKK"),
            ("DKK", "DKK"),
            ("瑞士法郎", "CHF"),
            ("CHF", "CHF"),
            ("瑞典克朗", "SEK"),
            ("挪威克朗", "NOK"),
            ("加拿大元", "CAD"),
            ("加元", "CAD"),
            ("澳大利亚元", "AUD"),
            ("澳元", "AUD"),
            ("新台币", "TWD"),
            ("台币", "TWD"),
            ("韩元", "KRW"),
            ("巴西雷亚尔", "BRL"),
            ("印度卢比", "INR"),
            ("新加坡元", "SGD"),
            ("南非兰特", "ZAR"),
            ("以色列新谢克尔", "ILS"),
        ],
    )
    def test_expanded_global_currency_labels(self, raw: str, expected: str) -> None:
        assert parse_currency_label(raw) == expected

    def test_non_usd_adr_fx_multipliers(self) -> None:
        assert abs(compute_fx_multiplier("丹麦克朗", "USD") - 0.141) < 1e-4
        assert abs(compute_fx_multiplier("CHF", "USD") - 1.13) < 1e-4
        assert abs(compute_fx_multiplier("SEK", "USD") - 0.092) < 1e-4
        assert abs(compute_fx_multiplier("NOK", "USD") - 0.090) < 1e-4
        assert abs(compute_fx_multiplier("BRL", "USD") - 0.17) < 1e-4
        assert abs(compute_fx_multiplier("INR", "USD") - 0.0118) < 1e-4
        assert abs(compute_fx_multiplier("ZAR", "USD") - 0.055) < 1e-4
        assert abs(compute_fx_multiplier("ILS", "USD") - 0.27) < 1e-4

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("BRK_A", "BRK_A"),
            ("BRK_B", "BRK_B"),
            ("LEN_B", "LEN_B"),
            ("106.BRK_B", "BRK_B"),
            ("106.LEN_B", "LEN_B"),
            ("LEN.B", "LEN_B"),
            ("LEN-B", "LEN_B"),
        ],
    )
    def test_dual_class_us_underscore_symbols(self, raw: str, expected: str) -> None:
        assert normalize_us_symbol(raw) == expected

    def test_share_count_sanity_guard_adr_mismatch_and_eps_fallback(self) -> None:
        # Case 1: ADR depositary ratio mismatch (>50% off) -> override shares = market_cap / price
        sh, mc = EastMoneyGlobalAdapter._reconcile_shares_and_market_cap(
            price=50.0,
            total_shares=10_000_000_000.0,  # 10x too high
            market_cap=50_000_000_000.0,
            latest_fs={"revenue": 10e9, "net_income": 2e9},
            latest_basic_eps=2.0,
        )
        assert sh == pytest.approx(1_000_000_000.0, rel=1e-6)
        assert mc == pytest.approx(50_000_000_000.0, rel=1e-6)

        # Case 2: Corrupted tiny market_cap (like AL: $13K vs $3B revenue) -> derive from abs(NI / EPS)
        sh2, mc2 = EastMoneyGlobalAdapter._reconcile_shares_and_market_cap(
            price=65.0,
            total_shares=200.0,
            market_cap=13_000.0,
            latest_fs={"revenue": 3_015_749_000.0, "net_income": 1_088_387_000.0},
            latest_basic_eps=9.35,
        )
        assert sh2 == pytest.approx(1_088_387_000.0 / 9.35, rel=1e-4)
        assert mc2 == pytest.approx(sh2 * 65.0, rel=1e-4)

        # Case 3: Missing market_cap -> derive shares from abs(NI / EPS)
        sh3, mc3 = EastMoneyGlobalAdapter._reconcile_shares_and_market_cap(
            price=40.0,
            total_shares=None,
            market_cap=None,
            latest_fs={"revenue": 5e9, "net_income": 500e6},
            latest_basic_eps=2.5,
        )
        assert sh3 == pytest.approx(200_000_000.0, rel=1e-6)
        assert mc3 == pytest.approx(8_000_000_000.0, rel=1e-6)

    @pytest.mark.parametrize(
        "industry",
        [
            "其他金融",
            "金融服务",
            "金融",
            "租赁",
            "信托",
            "银行",
            "保险",
            "证券",
            "多元金融",
            "Bank",
            "Insurance",
            "Financial",
        ],
    )
    def test_financial_industry_routing(self, industry: str) -> None:
        m_type, weights, notes = infer_industry_routing(industry)
        assert m_type == "financials"
        assert weights == {"industry": 0.65, "comps": 0.35}
        assert notes

    def test_trust_and_cyclical_routing_after_reit_removal(self) -> None:
        m_type, weights, _ = infer_industry_routing("信托")
        assert m_type == "financials"
        assert weights == {"industry": 0.65, "comps": 0.35}
        m_cyc, w_cyc, _ = infer_industry_routing("房地产")
        assert m_cyc is None
        assert w_cyc == {"dcf": 0.5, "comps": 0.5}


@_LIVE_NETWORK_SKIP
class TestV10StressTestLiveRegressions:
    def test_live_regressions_jpm_nvo_al_brkb_01606_06881(self, live_adapter: EastMoneyGlobalAdapter) -> None:
        # 1. US Bank (JPM): BMAININDICATOR revenue + financials routing + auto_peers
        b_jpm = live_adapter.fetch_company_bundle("JPM", market="US", lookback_years=5, auto_peers=True)
        inp_jpm = build_valuation_input(b_jpm)
        res_jpm, _ = run_valuation(inp_jpm)
        assert res_jpm["issues"]["errors"] == []
        assert inp_jpm["financials"]["revenue"] and inp_jpm["financials"]["revenue"] > 100_000.0
        assert inp_jpm.get("industry_model", {}).get("type") == "financials"
        assert len(b_jpm["peers_raw"]) >= 5
        tgt_jpm = res_jpm["market_outputs"]["target_price"]
        px_jpm = inp_jpm["market"]["current_price"]
        assert px_jpm and tgt_jpm and 0.25 <= (tgt_jpm / px_jpm) <= 2.5

        # 2. Non-USD ADR (NVO): DKK -> USD conversion eliminates +1,100% distortion
        b_nvo = live_adapter.fetch_company_bundle("NVO", market="US", lookback_years=5, auto_peers=True)
        inp_nvo = build_valuation_input(b_nvo)
        res_nvo, _ = run_valuation(inp_nvo)
        assert res_nvo["issues"]["errors"] == []
        assert b_nvo["report_currency"] == "DKK"
        assert 0.10 <= b_nvo["fx_rate"] <= 0.20
        tgt_nvo = res_nvo["market_outputs"]["target_price"]
        px_nvo = inp_nvo["market"]["current_price"]
        assert px_nvo and tgt_nvo and 0.25 <= (tgt_nvo / px_nvo) <= 3.5

        # 3. Share-count sanity guard (AL): eliminates +52M% distortion
        b_al = live_adapter.fetch_company_bundle("AL", market="US", lookback_years=5, auto_peers=True)
        inp_al = build_valuation_input(b_al)
        res_al, _ = run_valuation(inp_al)
        assert res_al["issues"]["errors"] == []
        assert inp_al["shares"]["basic"] and inp_al["shares"]["basic"] > 50.0
        tgt_al = res_al["market_outputs"]["target_price"]
        px_al = inp_al["market"]["current_price"]
        assert px_al and tgt_al and 0.25 <= (tgt_al / px_al) <= 3.5

        # 4. Dual-class underscore ticker + US insurer (BRK_B): quote resolution + IMAININDICATOR
        b_brk = live_adapter.fetch_company_bundle("BRK_B", market="US", lookback_years=5, auto_peers=True)
        inp_brk = build_valuation_input(b_brk)
        res_brk, _ = run_valuation(inp_brk)
        assert res_brk["issues"]["errors"] == []
        assert inp_brk["market"]["current_price"] and inp_brk["market"]["current_price"] > 100.0
        assert inp_brk["financials"]["revenue"] and inp_brk["financials"]["revenue"] > 100_000.0
        assert inp_brk.get("industry_model", {}).get("type") == "financials"
        tgt_brk = res_brk["market_outputs"]["target_price"]
        px_brk = inp_brk["market"]["current_price"]
        assert tgt_brk and 0.25 <= (tgt_brk / px_brk) <= 2.5

        # 5. HK 其他金融 (01606, 06881): routed to financials model, eliminating >+300% DCF outliers
        for hk_sym in ("01606", "06881"):
            b_hk = live_adapter.fetch_company_bundle(hk_sym, market="HK", lookback_years=5, auto_peers=True)
            inp_hk = build_valuation_input(b_hk)
            res_hk, _ = run_valuation(inp_hk)
            assert res_hk["issues"]["errors"] == []
            assert inp_hk.get("industry_model", {}).get("type") == "financials"
            assert len(b_hk["peers_raw"]) >= 5
            tgt_hk = res_hk["market_outputs"]["target_price"]
            px_hk = inp_hk["market"]["current_price"]
            assert px_hk and tgt_hk and 0.25 <= (tgt_hk / px_hk) <= 3.0


class TestV104USIndustryMapAndReitGuard:
    def test_static_us_industry_map_lookup(self) -> None:
        from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import lookup_us_industry

        sec_aapl, ind_aapl = lookup_us_industry("AAPL")
        assert sec_aapl == "Technology"
        assert ind_aapl

        sec_lft, ind_lft = lookup_us_industry("LFT")
        assert "Real Estate" in sec_lft or "Real Estate" in ind_lft

        sec_nvr, ind_nvr = lookup_us_industry("NVR")
        assert sec_nvr == "Consumer Discretionary"
        assert "Homebuilding" in ind_nvr

    def test_reit_and_real_estate_not_misrouted_to_financials(self) -> None:
        for label in (
            "Real Estate - Real Estate Investment Trusts",
            "Finance - Real Estate",
            "不动产信托",
        ):
            m_type, weights, _ = infer_industry_routing(label)
            assert m_type is None
            assert weights == {"dcf": 0.5, "comps": 0.5}

    def test_bilingual_us_tech_and_energy_routing(self) -> None:
        m_tech, w_tech, _ = infer_industry_routing("Technology - Computer Software: Prepackaged Software")
        assert m_tech is None
        assert w_tech == {"dcf": 0.55, "comps": 0.45}

        m_en, w_en, _ = infer_industry_routing("Energy - Integrated Oil Companies")
        assert m_en is None
        assert w_en == {"dcf": 0.5, "comps": 0.5}
