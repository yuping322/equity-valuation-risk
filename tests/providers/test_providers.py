"""Unit tests for the M1 unified data providers layer and risk_monitor PIT fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
)
from equity_valuation_risk.providers import (
    CorpusProvider,
    DataProvider,
    EastMoneyProvider,
    LixingerProvider,
    QDataProvider,
    RateLimiter,
    TTLCache,
    compute_restatement_diff,
    next_trading_day_open,
    pit_filter_records,
)
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import (
    LixingerAdapter as RiskMonitorLixingerAdapter,
)
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import (
    _pit_filter as risk_monitor_pit_filter,
)

# ---------------------------------------------------------------------------
# 1. PIT helpers: next_trading_day_open & pit_filter_records
# ---------------------------------------------------------------------------


def test_next_trading_day_open_conservative_alignment() -> None:
    # Monday 2025-04-28 -> Tuesday 2025-04-29T09:30:00+08:00
    assert next_trading_day_open("2025-04-28") == "2025-04-29T09:30:00+08:00"
    # Friday 2025-04-25 -> skips Saturday & Sunday -> Monday 2025-04-28T09:30:00+08:00
    assert next_trading_day_open("2025-04-25") == "2025-04-28T09:30:00+08:00"
    # Saturday 2025-04-26 -> Monday 2025-04-28T09:30:00+08:00
    assert next_trading_day_open("2025-04-26") == "2025-04-28T09:30:00+08:00"
    # Sunday 2025-04-27 -> Monday 2025-04-28T09:30:00+08:00
    assert next_trading_day_open("2025-04-27") == "2025-04-28T09:30:00+08:00"
    # ISO timestamp input is truncated safely
    assert next_trading_day_open("2025-04-25T19:45:00+08:00") == "2025-04-28T09:30:00+08:00"


def test_pit_filter_prioritizes_disclosure_dates_over_period_date() -> None:
    records = [
        # Period end 2024-12-31, disclosed 2025-04-20 -> MUST be excluded as_of 2025-03-15
        {"id": "fy24_late", "date": "2024-12-31", "reportDate": "2025-04-20"},
        # Period end 2024-09-30, disclosed 2024-10-28 -> included as_of 2025-03-15
        {"id": "q3_ok", "date": "2024-09-30", "reportDate": "2024-10-28"},
        # Announcement date after cutoff even though date is before -> excluded
        {"id": "ann_late", "date": "2024-12-31", "announcementDate": "2025-03-20"},
        # Declaration date after cutoff -> excluded
        {"id": "decl_late", "date": "2024-12-31", "declarationDate": "2025-03-16"},
        # Same-day disclosure (2025-03-15): included in default mode, excluded in strict_next_day
        {"id": "same_day", "date": "2024-12-31", "reportDate": "2025-03-15"},
    ]

    kept_default = [r["id"] for r in pit_filter_records(records, "2025-03-15")]
    assert kept_default == ["q3_ok", "same_day"]

    kept_strict = [r["id"] for r in pit_filter_records(records, "2025-03-15", strict_next_day=True)]
    assert kept_strict == ["q3_ok"]

    # On Monday 2025-03-17 (next weekday after Saturday 2025-03-15), same_day becomes visible
    kept_monday = [r["id"] for r in pit_filter_records(records, "2025-03-17", strict_next_day=True)]
    assert "same_day" in kept_monday


# ---------------------------------------------------------------------------
# 2. Restatement .t vs .t_r diff & PIT suppression
# ---------------------------------------------------------------------------


def test_restatement_diff_and_pit_awareness() -> None:
    # Visible negative restatement (restatement_date <= as_of_date): .t=original(1000), .t_r=restated(900)
    eff, diff, suppressed = compute_restatement_diff(
        t_val=1000.0,
        tr_val=900.0,
        restatement_date="2025-04-25",
        as_of_date="2025-05-01",
    )
    assert eff == 900.0
    assert suppressed is False
    assert diff is not None
    assert diff["reported"] == 1000.0
    assert diff["restated"] == 900.0
    assert diff["diff"] == pytest.approx(-100.0)
    assert diff["diff_pct"] == pytest.approx(-0.10)

    # Future restatement (restatement_date > as_of_date) -> suppress & use original .t
    eff_pit, diff_pit, suppressed_pit = compute_restatement_diff(
        t_val=1000.0,
        tr_val=900.0,
        restatement_date="2025-06-01",
        as_of_date="2025-05-01",
    )
    assert eff_pit == 1000.0
    assert diff_pit is None
    assert suppressed_pit is True


# ---------------------------------------------------------------------------
# 3. TTLCache & RateLimiter
# ---------------------------------------------------------------------------


def test_ttl_cache_memory_and_file_deterministic_keys(tmp_path: Path) -> None:
    # Deterministic SHA-256 key independent of dict key order
    k1 = TTLCache.make_key("lixinger:cn/company", {"b": 2, "a": [1, 3]})
    k2 = TTLCache.make_key("lixinger:cn/company", {"a": [1, 3], "b": 2})
    assert k1 == k2
    assert len(k1) == 64

    # :memory: cache with TTL expiration
    with TTLCache(":memory:") as mem_cache:
        mem_cache.set(k1, {"val": 42}, ttl_seconds=60)
        assert mem_cache.get(k1) == {"val": 42}
        mem_cache.set(k1, {"val": 99}, ttl_seconds=0.05)
        assert mem_cache.get(k1) == {"val": 99}
        time.sleep(0.08)
        assert mem_cache.get(k1) is None

    # File-backed SQLite cache persistence across instances
    db_file = tmp_path / "cache" / "providers.sqlite3"
    c1 = TTLCache(db_file)
    c1.set(k1, [1, 2, 3], ttl_seconds=120)
    c1.close()

    c2 = TTLCache(db_file)
    assert c2.get(k1) == [1, 2, 3]
    c2.delete(k1)
    assert c2.get(k1) is None
    c2.close()

    # RateLimiter sanity
    rl = RateLimiter(calls_per_second=1000.0)
    rl.wait()
    rl.wait()


# ---------------------------------------------------------------------------
# 4. LixingerProvider (mocked query_fn, offline deterministic + CanonicalFinancialLedger)
# ---------------------------------------------------------------------------


def test_lixinger_provider_full_ledger_pit_restatement_and_cash_gap() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _mock_query(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append((endpoint, params))
        if endpoint == "cn/company":
            return {"code": 1, "data": [{"stockCode": "600519", "name": "贵州茅台", "fsType": "non_financial"}]}
        if endpoint == "cn/company/industries":
            return {
                "code": 1,
                "data": [
                    {"source": "sw_2021", "level": "one", "name": "食品饮料", "stockCode": "801120"},
                    {"source": "sw_2021", "level": "three", "name": "白酒Ⅲ", "stockCode": "851251"},
                ],
            }
        if endpoint == "cn/company/fs/non_financial":
            return {
                "code": 1,
                "data": [
                    {
                        "stockCode": "600519",
                        "date": "2024-12-31",
                        "reportDate": "2025-04-02",
                        "auditOpinionType": "unqualified",
                        "q": {
                            "ps": {
                                "oi": {"t": 1700e8, "t_r": 1680e8},
                                "oc": {"t": 150e8},
                                "op": {"t": 1150e8},
                                "np": {"t": 880e8, "t_r": 880e8},
                                "npatoshopc": {"t": 860e8, "t_r": 850e8},
                                "npatoshopc_nrgal": {"t": 855e8},
                                "it": {"t": 270e8},
                                "fe_ie": {"t": 1.2e8},
                                "fe_ii": {"t": 18.5e8},
                                "r_d_e": {"t": 2.1e8},
                            },
                            "bs": {
                                "c_and_ce": {"t": 1500e8},
                                "st_b": {"t": 0.0},
                                "ncl_w1y": {"t": 1.0e8},
                                "lt_b": {"t": 0.0},
                                "bp": {"t": 0.0},
                                "ll": {"t": 4.5e8},
                                "oei_pb": {"t": 12.0e8},
                                "de": {"t": 3.3e8},
                                "ta": {"t": 2900e8},
                                "tl": {"t": 520e8},
                                "te": {"t": 2380e8},
                                "teatoshopc": {"t": 2300e8, "t_r": 2250e8},
                                "mi": {"t": 80e8},
                                "ar": {"t": 0.5e8},
                                "o_r": {"t": 0.8e8},
                                "inv": {"t": 500e8},
                                "ap": {"t": 30e8},
                                "gw": {"t": 0.0},
                                "lt_ei": {"t": 5.0e8},
                            },
                            "cfs": {
                                "ncffoa": {"t": 920e8},
                                "c_and_ce_at_eop": {"t": 1250e8},
                                "cpfa_ia_and_ol_ta": {"t": 45e8},
                                "da": {"t": 20e8},
                            },
                        },
                    },
                    # Future reportDate > as_of (2025-05-01) -> MUST be filtered out!
                    {
                        "stockCode": "600519",
                        "date": "2025-03-31",
                        "reportDate": "2025-05-05",
                        "q": {"ps": {"oi": {"t": 500e8}}},
                    },
                ],
            }
        if endpoint == "cn/company/fundamental/non_financial":
            return {
                "code": 1,
                "data": [{"date": "2025-04-30", "mc": 1.95e12, "fmc": 1.95e12, "pe_ttm": 22.5, "pb": 8.4, "sp": 1550.0}],
            }
        if endpoint == "cn/company/candlestick":
            return {"code": 1, "data": [{"date": "2025-04-30", "close": 1550.0, "volume": 2500000, "amount": 3.8e9}]}
        if endpoint == "cn/company/inquiry":
            return {
                "code": 1,
                "data": [
                    {"date": "2025-04-10", "title": "年报问询函"},
                    {"date": "2025-05-10", "title": "未来问询函"},  # Filtered out by PIT
                ],
            }
        if endpoint == "cn/company/measures":
            return {"code": 1, "data": [{"date": "2025-03-01", "title": "警示函"}]}
        if endpoint == "cn/company/pledge":
            return {"code": 1, "data": [{"date": "2025-04-15", "accumulatedPledgeRatioOfControllingShareholder": 0.02}]}
        if endpoint == "macro/national-debt":
            return {"code": 1, "data": [{"date": "2025-04-30", "tcm_y10": 1.65}]}
        return {"code": 1, "data": []}

    provider = LixingerProvider(
        query_fn=_mock_query,
        rate_limiter=RateLimiter(1000.0),
    )
    assert isinstance(provider, DataProvider)
    assert provider.is_available is True

    raw_ledger = provider.fetch_ledger("600519.SH", as_of="2025-05-01", lookback_years=3)
    # Must cleanly deserialize into CanonicalFinancialLedger!
    canonical = CanonicalFinancialLedger.from_dict(raw_ledger)

    assert canonical.instrument_id == "CN:600519"
    assert canonical.symbol == "600519.SH"
    assert canonical.name == "贵州茅台"
    assert canonical.archetype == AccountingArchetype.INDUSTRIAL
    assert canonical.market_data is not None
    assert canonical.market_data.sw_l3_industry == "白酒Ⅲ"
    assert canonical.market_data.sw_l3_code == "851251"
    assert canonical.market_data.risk_free_rate_10y == pytest.approx(0.0165)

    # PIT filtered: only 2024-12-31 remains (2025-03-31 has reportDate 2025-05-05 > 2025-05-01)
    assert len(canonical.periods) == 1
    p = canonical.periods[0]
    assert p.report_period == "2024-12-31"
    assert p.published_date == "2025-04-02"
    assert p.known_at == "2025-04-03T09:30:00+08:00"
    assert p.audit_opinion == AuditOpinionType.STANDARD_UNQUALIFIED

    # Special accounting fields
    assert p.interest_expense == pytest.approx(1.2e8)
    assert p.interest_income == pytest.approx(18.5e8)
    assert p.capitalized_rd == pytest.approx(3.3e8)
    assert p.perpetual_bonds == pytest.approx(12.0e8)
    assert p.lease_liabilities == pytest.approx(4.5e8)

    # Restricted cash gap: monetary_funds (1500e8) - cash_and_equivalents_end (1250e8) = 250e8
    assert p.monetary_funds == pytest.approx(1500e8)
    assert p.cash_and_equivalents_end == pytest.approx(1250e8)
    assert raw_ledger["periods"][0]["restricted_cash_gap"] == pytest.approx(250e8)

    # .t (original) vs .t_r (restated) restatement diffs = t_r - t
    assert p.restatement_net_profit_diff == pytest.approx(-10e8)
    assert p.restatement_equity_diff == pytest.approx(-50e8)
    assert raw_ledger["periods"][0]["has_restatement"] is True
    assert raw_ledger["periods"][0]["restatement_diffs"]["revenue"]["diff"] == pytest.approx(-20e8)
    assert "net_income" not in raw_ledger["periods"][0]["restatement_diffs"]

    # Governance & risk endpoints PIT-filtered
    assert len(canonical.governance.inquiry_letters) == 1
    assert canonical.governance.inquiry_letters[0]["title"] == "年报问询函"
    assert len(canonical.governance.regulatory_measures) == 1
    assert canonical.governance.pledge_ratio_pct == pytest.approx(2.0)
    assert canonical.governance.is_st is False

    # Second call with same args hits cache (no extra upstream calls)
    n_calls_before = len(calls)
    provider.fetch_ledger("600519.SH", as_of="2025-05-01", lookback_years=3)
    assert len(calls) == n_calls_before


# ---------------------------------------------------------------------------
# 5. EastMoneyProvider (datacenter + companyType financial routing + ST + releases)
# ---------------------------------------------------------------------------


def test_eastmoney_provider_general_pit_cash_gap_st_and_releases() -> None:
    def _mock_get_json(url: str, params: dict[str, Any] | None) -> Any:
        p = params or {}
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "*ST测试", "EM2016": "医药制造"}]}
        if "datacenter-web.eastmoney.com" in url:
            rn = p.get("reportName")
            if rn == "RPT_F10_FINANCE_GINCOME":
                return {
                    "result": {
                        "data": [
                            {
                                "REPORT_DATE": "2024-12-31 00:00:00",
                                "NOTICE_DATE": "2025-04-28 00:00:00",
                                "OPINION_TYPE": "保留意见",
                                "TOTAL_OPERATE_INCOME": 5e8,
                                "PARENT_NETPROFIT": -1e8,
                                "FE_INTEREST_EXPENSE": 3e7,
                                "FE_INTEREST_INCOME": 2e6,
                            },
                            {
                                "REPORT_DATE": "2025-03-31 00:00:00",
                                "NOTICE_DATE": "2025-05-06 00:00:00",  # Future NOTICE_DATE -> filtered out
                                "TOTAL_OPERATE_INCOME": 2e8,
                            },
                        ]
                    }
                }
            if rn == "RPT_F10_FINANCE_GBALANCE":
                return {
                    "result": {
                        "data": [
                            {
                                "REPORT_DATE": "2024-12-31 00:00:00",
                                "NOTICE_DATE": "2025-04-28 00:00:00",
                                "MONETARYFUNDS": 4e8,
                                "DEVELOP_EXPENSE": 1.5e7,
                                "LEASE_LIAB": 8e6,
                                "OTHER_EQUITY_TOOL_PB": 5e7,
                                "TOTAL_ASSETS": 20e8,
                                "TOTAL_LIABILITIES": 14e8,
                                "TOTAL_PARENT_EQUITY": 6e8,
                            }
                        ]
                    }
                }
            if rn == "RPT_F10_FINANCE_GCASHFLOW":
                return {
                    "result": {
                        "data": [
                            {
                                "REPORT_DATE": "2024-12-31 00:00:00",
                                "NOTICE_DATE": "2025-04-28 00:00:00",
                                "NETCASH_OPERATE": -4e7,
                                "END_CCE": 1.2e8,
                            }
                        ]
                    }
                }
            if rn == "RPT_LIFT_STAGE":
                return {
                    "result": {
                        "data": [
                            {
                                "FREE_DATE": "2025-06-15 00:00:00",
                                "FREE_SHARES": 5_000_000,
                                "FREE_MARKET_CAP": 1.5e8,
                                "FREE_RATIO": 0.12,
                                "FREE_SHARES_TYPE": "首发原股东限售股份",
                            }
                        ]
                    }
                }
        return {}

    em = EastMoneyProvider(get_json_fn=_mock_get_json, rate_limiter=RateLimiter(1000.0))
    assert isinstance(em, DataProvider)
    raw_ledger = em.fetch_ledger("000002.SZ", as_of="2025-05-01", lookback_years=3)
    canonical = CanonicalFinancialLedger.from_dict(raw_ledger)

    assert canonical.symbol == "000002.SZ"
    assert canonical.governance.is_st is True
    assert canonical.governance.lockup_unlock_90d_pct == pytest.approx(12.0)
    assert len(canonical.periods) == 1

    p = canonical.periods[0]
    assert p.report_period == "2024-12-31"
    assert p.published_date == "2025-04-28"
    assert p.audit_opinion == AuditOpinionType.QUALIFIED
    assert p.monetary_funds == pytest.approx(4e8)
    assert p.cash_and_equivalents_end == pytest.approx(1.2e8)
    assert raw_ledger["periods"][0]["restricted_cash_gap"] == pytest.approx(2.8e8)
    assert p.capitalized_rd == pytest.approx(1.5e7)
    assert p.lease_liabilities == pytest.approx(8e6)
    assert p.perpetual_bonds == pytest.approx(5e7)

    assert len(raw_ledger["restricted_releases"]) == 1
    assert raw_ledger["restricted_releases"][0]["free_date"] == "2025-06-15"


def test_eastmoney_provider_company_type_bank_routing() -> None:
    def _mock_bank_get_json(url: str, params: dict[str, Any] | None) -> Any:
        p = params or {}
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "招商银行", "EM2016": "银行"}]}
        if "datacenter-web.eastmoney.com" in url:
            return {"result": {"data": []}}
        if "zcfzbDateAjaxNew" in url and p.get("companyType") == "3":
            return {"data": [{"REPORT_DATE": "2024-12-31 00:00:00"}]}
        if "zcfzbAjaxNew" in url and p.get("companyType") == "3":
            return {"data": [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "TOTAL_ASSETS": 1.2e13}]}
        if "xjllbAjaxNew" in url and p.get("companyType") == "3":
            return {"data": [{"REPORT_DATE": "2024-12-31", "NETCASH_OPERATE": 2e11}]}
        if "lrbAjaxNew" in url and p.get("companyType") == "3":
            return {"data": [{"REPORT_DATE": "2024-12-31", "OPERATE_INCOME": 3.3e11, "PARENT_NETPROFIT": 1.48e11}]}
        return {"data": []}

    em = EastMoneyProvider(get_json_fn=_mock_bank_get_json, rate_limiter=RateLimiter(1000.0))
    raw_ledger = em.fetch_ledger("600036.SH", as_of="2025-04-01")
    canonical = CanonicalFinancialLedger.from_dict(raw_ledger)
    assert canonical.archetype == AccountingArchetype.FINANCIAL
    assert raw_ledger["fs_type"] == "bank"
    assert raw_ledger["provenance"]["company_type"] == "3"
    assert len(canonical.periods) == 1
    assert canonical.periods[0].total_assets == pytest.approx(1.2e13)


# ---------------------------------------------------------------------------
# 6. CorpusProvider & QDataProvider
# ---------------------------------------------------------------------------


def test_corpus_provider_json_and_pit_slicing_and_qdata_placeholder(tmp_path: Path) -> None:
    corpus_payload = {
        "instrument_id": "CN:600519",
        "symbol": "600519.SH",
        "name": "贵州茅台",
        "periods": [
            {
                "report_period": "2024-09-30",
                "published_date": "2024-10-26",
                "known_at": "2024-10-28T09:30:00+08:00",
                "revenue": 1200e8,
            },
            {
                "report_period": "2024-12-31",
                "published_date": "2025-04-03",
                "known_at": "2025-04-04T09:30:00+08:00",
                "revenue": 1700e8,
            },
        ],
    }
    (tmp_path / "600519.json").write_text(json.dumps(corpus_payload, ensure_ascii=False), encoding="utf-8")

    cp = CorpusProvider(tmp_path)
    assert isinstance(cp, DataProvider)
    assert cp.is_available is True

    # as_of 2025-03-01 slices out the 2024-12-31 period (disclosed 2025-04-03)
    sliced = cp.fetch_ledger("600519.SH", as_of="2025-03-01")
    canonical = CanonicalFinancialLedger.from_dict(sliced)
    assert len(canonical.periods) == 1
    assert canonical.periods[0].report_period == "2024-09-30"

    # Missing symbol raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        cp.fetch_ledger("000001.SZ", as_of="2025-03-01")

    # QDataProvider placeholder
    qd = QDataProvider()
    assert isinstance(qd, DataProvider)
    assert qd.is_available is False
    with pytest.raises(NotImplementedError):
        qd.fetch_ledger("600519.SH", as_of="2025-03-01")


# ---------------------------------------------------------------------------
# 7. Regression tests for risk_monitor/data/lixinger_adapter.py fixes
# ---------------------------------------------------------------------------


def test_risk_monitor_lixinger_adapter_pit_and_q_prefixed_metrics() -> None:
    # _pit_filter must prioritize reportDate over date
    rows = [
        {"date": "2024-12-31", "reportDate": "2025-04-20"},
        {"date": "2024-09-30", "reportDate": "2024-10-25"},
    ]
    kept = risk_monitor_pit_filter(rows, "2025-03-01")
    assert len(kept) == 1
    assert kept[0]["date"] == "2024-09-30"

    # fetch_financial_statements must send real q.-prefixed Lixinger metrics
    captured_metrics: list[str] = []

    def _capture_query(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        if endpoint.startswith("cn/company/fs/"):
            captured_metrics.extend(params.get("metricsList") or [])
        return {"code": 1, "data": []}

    adapter = RiskMonitorLixingerAdapter(query_fn=_capture_query, rate_limiter=RateLimiter(1000.0))
    adapter.fetch_financial_statements(["600519"], "2025-05-01")
    assert captured_metrics == [
        "q.bs.gw.t",
        "q.bs.teatoshopc.t",
        "q.ps.npatoshopc.t",
        "q.ps.npadnrpatoshaopc.t",
        "q.ps.oi.t",
        "q.cfs.ncffoa.t",
    ]


# ---------------------------------------------------------------------------
# 8. Audit regression tests: Lixinger official enums/fields, ST guard, END_CASH, pcar VETO
# ---------------------------------------------------------------------------


def test_normalize_audit_opinion_all_official_lixinger_enums() -> None:
    from equity_valuation_risk.providers.protocol import normalize_audit_opinion

    assert normalize_audit_opinion("unqualified_opinion") == "STANDARD_UNQUALIFIED"
    assert (
        normalize_audit_opinion("unqualified_opinion_with_highlighted_matter_paragraph")
        == "UNQUALIFIED_WITH_EMPHASIS"
    )
    assert normalize_audit_opinion("explanatory_statement") == "UNQUALIFIED_WITH_EMPHASIS"
    assert normalize_audit_opinion("qualified_opinion") == "QUALIFIED"
    assert normalize_audit_opinion("qualified_opinion_with_explanatory_notes") == "QUALIFIED"
    assert normalize_audit_opinion("adverse_opinion") == "ADVERSE"
    assert normalize_audit_opinion("disclaimer_of_opinion") == "DISCLAIMER"
    assert normalize_audit_opinion("unable_to_express_an_opinion") == "DISCLAIMER"
    assert normalize_audit_opinion("拒绝表示意见") == "DISCLAIMER"


def test_lixinger_official_ps_fields_pledge_and_st_false_positive_guard() -> None:
    def _mock_official_query(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        if endpoint == "cn/company":
            # English name starting with "St" must NOT trigger ST false positive
            return {"code": 1, "data": [{"stockCode": "600888", "name": "Starbucks China", "fsType": "non_financial"}]}
        if endpoint == "cn/company/fs/non_financial":
            return {
                "code": 1,
                "data": [
                    {
                        "stockCode": "600888",
                        "date": "2024-12-31",
                        "reportDate": "2025-04-10",
                        "auditOpinionType": "unable_to_express_an_opinion",
                        "q": {
                            "ps": {
                                "oi": {"t": 1000e6, "t_r": 800e6},
                                "npatoshopc": {"t": 100e6, "t_r": 60e6},
                                "npadnrpatoshaopc": {"t": 55e6},
                                "ite": {"t": 15e6},
                                "ieife": {"t": 12e6},
                                "iiife": {"t": 3e6},
                                "rade": {"t": 40e6},
                                "crade": {"t": 10e6},
                                "ciofv": {"t": 8e6},
                                "tfci_r": {"t": 0.42},
                                "tfsp_r": {"t": 0.35},
                            },
                            "bs": {
                                "c_and_ce": {"t": 200e6},
                                "g": {"t": 50e6},
                                "ta": {"t": 1500e6},
                                "tl": {"t": 700e6},
                                "teatoshopc": {"t": 800e6, "t_r": 700e6},
                            },
                            "cfs": {
                                "ncffoa": {"t": 90e6},
                                "c_and_ce_at_eop": {"t": 180e6},
                            },
                        },
                    }
                ],
            }
        if endpoint == "cn/company/pledge":
            return {
                "code": 1,
                "data": [{"date": "2025-04-20", "accumulatedPledgePercentageOfTotalEquity": 0.385}],
            }
        if endpoint == "cn/company/measures":
            return {
                "code": 1,
                "data": [
                    {
                        "date": "2025-04-22",
                        "type": "pcar",
                        "displayTypeText": "公开谴责及认定",
                        "linkText": "关于对相关当事人予以纪律处分的决定",
                        "linkUrl": "https://example.com/measure.pdf",
                    }
                ],
            }
        return {"code": 1, "data": []}

    provider = LixingerProvider(query_fn=_mock_official_query, rate_limiter=RateLimiter(1000.0))
    raw = provider.fetch_ledger("600888.SH", as_of="2025-05-01")
    canonical = CanonicalFinancialLedger.from_dict(raw)

    assert canonical.governance.is_st is False
    assert canonical.governance.pledge_ratio_pct == pytest.approx(38.5)
    p = canonical.periods[0]
    assert p.audit_opinion == AuditOpinionType.DISCLAIMER
    assert p.deducted_net_profit == pytest.approx(55e6)
    assert p.interest_expense == pytest.approx(12e6)
    assert p.interest_income == pytest.approx(3e6)
    assert p.capitalized_rd == pytest.approx(10e6)
    assert p.total_rd == pytest.approx(50e6)
    assert p.fair_value_change_gain == pytest.approx(8e6)
    assert p.top5_customer_ratio == pytest.approx(0.42)
    assert p.top5_supplier_ratio == pytest.approx(0.35)
    assert p.goodwill == pytest.approx(50e6)
    assert p.restatement_net_profit_diff == pytest.approx(-40e6)
    assert p.restatement_equity_diff == pytest.approx(-100e6)
    assert raw["periods"][0]["income_tax"] == pytest.approx(15e6)

    # Verify pcar regulatory measure triggers VETO even without Chinese keywords in title
    from equity_valuation_risk.core.gate.rules import (
        evaluate_audit_restatement_regulatory,
    )
    from equity_valuation_risk.core.ledger import GovernanceSnapshot
    from equity_valuation_risk.core.verdict import GateAction

    outcome = evaluate_audit_restatement_regulatory(
        periods=[],
        governance=GovernanceSnapshot(
            regulatory_measures=[{"date": "2025-04-22", "type": "pcar", "linkText": "disciplinary action"}]
        ),
        decision_at="2025-05-01",
    )
    assert outcome.action == GateAction.VETO


def test_eastmoney_end_cash_fallback_and_st_name_guard() -> None:
    from equity_valuation_risk.providers.eastmoney_provider import _is_st_name

    assert _is_st_name("*ST测试") is True
    assert _is_st_name("ST康美") is True
    assert _is_st_name("S*ST华塑") is True
    assert _is_st_name("乐视退") is True
    assert _is_st_name("Starbucks") is False
    assert _is_st_name("Standard Group") is False

    def _mock_em(url: str, params: dict[str, Any] | None) -> Any:
        p = params or {}
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "StandardTech", "EM2016": "软件开发"}]}
        if "datacenter-web.eastmoney.com" in url:
            rn = p.get("reportName")
            if rn == "RPT_F10_FINANCE_GBALANCE":
                return {
                    "result": {
                        "data": [
                            {
                                "REPORT_DATE": "2024-12-31 00:00:00",
                                "NOTICE_DATE": "2025-04-10 00:00:00",
                                "MONETARYFUNDS": 3e8,
                                "TOTAL_ASSETS": 10e8,
                                "TOTAL_LIABILITIES": 4e8,
                                "TOTAL_PARENT_EQUITY": 6e8,
                            }
                        ]
                    }
                }
            if rn == "RPT_F10_FINANCE_GCASHFLOW":
                return {
                    "result": {
                        "data": [
                            {
                                "REPORT_DATE": "2024-12-31 00:00:00",
                                "NOTICE_DATE": "2025-04-10 00:00:00",
                                "NETCASH_OPERATE": 8e7,
                                "END_CASH": 2.4e8,
                            }
                        ]
                    }
                }
        return {}

    em = EastMoneyProvider(get_json_fn=_mock_em, rate_limiter=RateLimiter(1000.0))
    raw = em.fetch_ledger("300001.SZ", as_of="2025-05-01")
    canonical = CanonicalFinancialLedger.from_dict(raw)
    assert canonical.governance.is_st is False
    assert canonical.periods[0].cash_and_equivalents_end == pytest.approx(2.4e8)
    assert raw["periods"][0]["restricted_cash_gap"] == pytest.approx(0.6e8)


def test_lixinger_live_schema_sw2021_l3_without_level_and_profile_fallback() -> None:
    """Live Lixinger cn/company/industries omits 'level' and cn/company may 403 on free tier."""

    def fake_query(endpoint: str, params: dict) -> dict:
        if endpoint == "cn/company":
            raise RuntimeError("403 Client Error: Forbidden")
        if endpoint == "cn/company/profile":
            return {"code": 1, "data": [{"stockCode": "600519", "companyName": "贵州茅台酒股份有限公司"}]}
        if endpoint == "cn/company/industries":
            return {
                "code": 1,
                "data": [
                    {"areaCode": "cn", "stockCode": "340000", "source": "sw_2021", "name": "食品饮料"},
                    {"areaCode": "cn", "stockCode": "340500", "source": "sw_2021", "name": "白酒"},
                    {"areaCode": "cn", "stockCode": "340501", "source": "sw_2021", "name": "白酒"},
                ],
            }
        return {"code": 1, "data": []}

    provider = LixingerProvider(query_fn=fake_query, rate_limiter=RateLimiter(calls_per_second=1000.0))
    ledger = provider.fetch_ledger("600519", as_of="2026-05-15", lookback_years=1)
    assert ledger["name"] == "贵州茅台酒股份有限公司"
    assert ledger["market_data"]["sw_l3_code"] == "340501"
    assert ledger["market_data"]["sw_l3_industry"] == "白酒"


def test_eastmoney_provider_push2_quote_backfill_and_fallback() -> None:
    """EastMoneyProvider backfills price, shares_outstanding, market_cap, pe_ttm, and pb from push2."""
    def _mock_em_with_quote(url: str, params: dict[str, Any] | None) -> Any:
        params = params or {}
        if "push2.eastmoney.com" in url:
            assert params.get("secid") == "1.688578"
            return {
                "data": {
                    "f43": 7948,
                    "f57": "688578",
                    "f58": "艾力斯",
                    "f84": 450000000.0,
                    "f85": 450000000.0,
                    "f116": 35766000000.0,
                    "f117": 35766000000.0,
                    "f162": 1150,
                    "f167": 400,
                    "f170": -139,
                }
            }
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "艾力斯", "EM2016": "生物医药"}]}
        if "RPT_F10_FINANCE_MAINFINADATA" in str(params.get("reportName")):
            return {"result": {"data": []}}
        return {"result": {"data": []}}

    em = EastMoneyProvider(get_json_fn=_mock_em_with_quote, rate_limiter=RateLimiter(1000.0))
    ledger = em.fetch_ledger("688578.SH", "2026-12-22")
    md = ledger["market_data"]
    assert md["price"] == pytest.approx(79.48)
    assert md["shares_outstanding"] == pytest.approx(450000000.0)
    assert md["market_cap"] == pytest.approx(35766000000.0)
    assert md["float_market_cap"] == pytest.approx(35766000000.0)
    assert md["pe_ttm"] == pytest.approx(11.5)
    assert md["pb"] == pytest.approx(4.0)

    # Graceful fallback when push2 returns "-" placeholders or raises
    def _mock_em_dash_quote(url: str, params: dict[str, Any] | None) -> Any:
        if "push2.eastmoney.com" in url:
            return {"data": {"f43": "-", "f84": "-", "f116": "-", "f162": "-", "f167": "-"}}
        if "CompanySurvey" in url:
            return {"jbzl": [{"SECURITY_NAME_ABBR": "艾力斯"}]}
        return {"result": {"data": []}}

    em_dash = EastMoneyProvider(get_json_fn=_mock_em_dash_quote, rate_limiter=RateLimiter(1000.0))
    ledger_dash = em_dash.fetch_ledger("688578.SH", "2026-12-22")
    assert ledger_dash["market_data"]["price"] == 0.0
    assert ledger_dash["market_data"]["shares_outstanding"] == 0.0
    assert ledger_dash["market_data"]["pe_ttm"] is None
