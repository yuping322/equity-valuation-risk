"""Adversarial and edge-case regression tests for PIT safety, sanitization, and archetypes."""

from __future__ import annotations

import json
import math
from pathlib import Path

from equity_valuation_risk.agent_bridge.dossier import generate_investigation_dossier
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.verdict import GateAction
from equity_valuation_risk.providers.protocol import _pit_slice_ledger, normalize_cn_symbol


def test_ledger_from_dict_sanitizes_null_and_none_fields() -> None:
    ledger = CanonicalFinancialLedger.from_dict(
        {
            "instrument_id": "600519.SH",
            "symbol": "600519",
            "name": "NullTest",
            "as_of": "2024-05-01",
            "archetype": "INDUSTRIAL",
            "periods": [
                {
                    "report_period": "2023-12-31",
                    "published_date": "2024-04-01",
                    "known_at": "2024-04-02",
                    "revenue": None,
                    "net_profit_parent": None,
                    "monetary_funds": None,
                    "total_assets": None,
                    "parent_equity": None,
                    "restatement_reason": None,
                    "audit_opinion": None,
                }
            ],
            "governance": {
                "inquiry_letters": None,
                "regulatory_measures": None,
                "pledge_ratio_pct": None,
                "delist_risk_flags": None,
                "is_st": None,
            },
            "market_data": {
                "as_of": "2024-05-01",
                "price": None,
                "market_cap": None,
                "shares_outstanding": None,
                "sw_l3_industry": None,
            },
            "data_sources": None,
        }
    )
    verdict = evaluate_ledger(ledger, decision_at="2024-05-01")
    payload = verdict.to_dict()
    json.dumps(payload, allow_nan=False)
    assert verdict.quant_only_gate.action == GateAction.PASS
    assert verdict.deterministic_hash == verdict.compute_hash()


def test_ledger_sanitizes_nan_and_inf_for_strict_json() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="600519.SH",
        symbol="600519",
        name="NanTest",
        as_of="2024-05-01",
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-01",
                known_at="2024-04-02",
                revenue=float("nan"),
                net_profit_parent=float("inf"),
                operating_profit=float("-inf"),
                monetary_funds=100.0,
                total_assets=1000.0,
                parent_equity=500.0,
                top5_customer_ratio=float("nan"),
            )
        ],
        market_data=MarketSnapshot(
            as_of="2024-05-01",
            price=float("nan"),
            shares_outstanding=10.0,
            market_cap=1000.0,
            pe_ttm=float("inf"),
        ),
    )
    assert math.isfinite(ledger.periods[0].revenue)
    assert ledger.periods[0].top5_customer_ratio is None
    assert ledger.market_data is not None and ledger.market_data.pe_ttm is None

    verdict = evaluate_ledger(ledger, decision_at="2024-05-01")
    json.dumps(verdict.to_dict(), allow_nan=False)


def test_governance_inquiry_and_regulatory_measures_pit_filtered() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="000001.SZ",
        symbol="000001",
        name="GovPIT",
        as_of="2024-06-01",
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-01",
                known_at="2024-04-02",
                revenue=1000.0,
                net_profit_parent=100.0,
                monetary_funds=200.0,
                cash_and_equivalents_end=200.0,
                total_assets=1000.0,
                parent_equity=600.0,
            )
        ],
        governance=GovernanceSnapshot(
            inquiry_letters=[
                {"date": "2024-05-15", "title": "Future inquiry letter"},
            ],
            regulatory_measures=[
                {"date": "2024-05-20", "title": "Future CSRC investigation", "type": "立案调查"},
            ],
        ),
    )
    # Before May 15/20: future items must NOT trigger VETO or WATCH
    v_early = evaluate_ledger(ledger, decision_at="2024-04-15")
    assert v_early.quant_only_gate.action == GateAction.PASS
    assert "AUDIT_RESTATEMENT_REGULATORY" not in v_early.quant_only_gate.triggered_rules

    # Dossier at 2024-04-15 must also not surface future inquiry/measure
    d_early = generate_investigation_dossier(ledger, v_early)
    trigger_codes_early = {t["trigger_code"] for t in d_early["quantitative_triggers"]}
    assert "EXCHANGE_INQUIRY_LETTER" not in trigger_codes_early
    assert "REGULATORY_MEASURE" not in trigger_codes_early

    # On/after May 20: CSRC investigation must trigger VETO
    v_late = evaluate_ledger(ledger, decision_at="2024-05-25")
    assert v_late.quant_only_gate.action == GateAction.VETO
    assert "AUDIT_RESTATEMENT_REGULATORY" in v_late.quant_only_gate.triggered_rules


def test_dossier_respects_financial_archetype_pit_periods_and_benign_restatement() -> None:
    # 1. FINANCIAL bank with statutory reserve gap should NOT trigger RESTRICTED_CASH_SPIKE
    bank = CanonicalFinancialLedger(
        instrument_id="600036.SH",
        symbol="600036",
        name="ChinaMerchantsBank",
        as_of="2024-05-01",
        archetype=AccountingArchetype.FINANCIAL,
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-03-26",
                known_at="2024-03-27",
                revenue=3391e8,
                net_profit_parent=1466e8,
                monetary_funds=6000e8,
                cash_and_equivalents_end=1500e8,
                total_assets=110000e8,
                total_liabilities=100000e8,
                parent_equity=10000e8,
                restatement_equity_diff=-50e8,
                restatement_reason="accounting_standard_change",
            )
        ],
    )
    v_bank = evaluate_ledger(bank, decision_at="2024-05-01")
    d_bank = generate_investigation_dossier(bank, v_bank)
    codes = {t["trigger_code"] for t in d_bank["quantitative_triggers"]}
    assert "RESTRICTED_CASH_SPIKE" not in codes
    assert "NEGATIVE_RESTATEMENT" not in codes

    # 2. Future period in ledger must NOT leak into dossier triggers
    pit_ledger = CanonicalFinancialLedger(
        instrument_id="000002.SZ",
        symbol="000002",
        name="DossierPIT",
        as_of="2024-04-01",
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-03-20",
                known_at="2024-03-21",
                revenue=1000.0,
                net_profit_parent=100.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=490.0,
                total_assets=1000.0,
                parent_equity=600.0,
            ),
            FinancialPeriod(
                report_period="2024-03-31",
                published_date="2024-04-28",
                known_at="2024-04-29",
                revenue=1000.0,
                net_profit_parent=100.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=100.0,
                total_assets=1000.0,
                parent_equity=600.0,
            ),
        ],
    )
    v_pit = evaluate_ledger(pit_ledger, decision_at="2024-04-01")
    d_pit = generate_investigation_dossier(pit_ledger, v_pit)
    assert d_pit["quantitative_triggers"] == []


def test_normalize_cn_symbol_handles_bse_920_and_pit_slice_uses_known_at() -> None:
    assert normalize_cn_symbol("920001") == ("920001", "920001.BJ", "BJ920001")
    assert normalize_cn_symbol("900901") == ("900901", "900901.SH", "SH900901")
    assert normalize_cn_symbol("830799") == ("830799", "830799.BJ", "BJ830799")

    sliced = _pit_slice_ledger(
        {
            "as_of": "2024-05-10",
            "periods": [
                {
                    "report_period": "2023-12-31",
                    "published_date": "2024-04-30",
                    "known_at": "2024-05-01T09:30:00+08:00",
                }
            ],
        },
        as_of="2024-04-30",
    )
    assert sliced["periods"] == []


def test_benchmark_corpus_strict_json_and_pit_invariants() -> None:
    manifest_path = Path(__file__).resolve().parents[2] / "benchmarks" / "corpus_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for case in manifest["cases"]:
        for snap in case["snapshots"]:
            ledger = CanonicalFinancialLedger.from_dict(snap["ledger"])
            verdict = evaluate_ledger(
                ledger,
                qualitative_facts=snap.get("optional_agent_facts"),
                decision_at=snap["as_of"],
            )
            json.dumps(verdict.to_dict(), allow_nan=False)
            assert verdict.deterministic_hash == verdict.compute_hash()


def test_normalizer_fact_amount_ignores_non_finite_values() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="600519.SH",
        symbol="600519",
        name="InfFactTest",
        as_of="2024-05-01",
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-01",
                known_at="2024-04-02",
                revenue=1000.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=500.0,
                total_assets=2000.0,
                parent_equity=1500.0,
            )
        ],
    )
    facts = {
        "accounting_facts": [
            {
                "fact_type": "off_balance_debt",
                "amount_cny": float("inf"),
                "source_tier": "official_filing",
                "known_at": "2024-04-15",
                "summary": "Corrupt infinity amount",
            }
        ],
        "event_facts": [],
    }
    verdict = evaluate_ledger(ledger, qualitative_facts=facts, decision_at="2024-05-01")
    assert math.isfinite(verdict.normalized.clean_debt)
    json.dumps(verdict.to_dict(), allow_nan=False)


def test_expectations_returns_unsupported_when_no_pit_periods_even_with_market_data() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="000001.SZ",
        symbol="000001",
        name="EmptyWithMarket",
        as_of="2024-05-01",
        periods=[],
        market_data=MarketSnapshot(
            as_of="2024-05-01",
            price=10.0,
            shares_outstanding=100.0,
            market_cap=1000.0,
        ),
    )
    verdict = evaluate_ledger(ledger, decision_at="2024-05-01")
    assert verdict.expectations.regime_label == "UNSUPPORTED"
    assert verdict.expectations.clean_epv_per_share is None


def test_fpe_exporter_deduplicates_conservatively_on_duplicate_instrument_ids() -> None:
    from equity_valuation_risk.exporters.fpe_restrictions import export_fpe_trading_restrictions

    v_veto = {
        "instrument_id": "600519.SH",
        "symbol": "600519",
        "as_of": "2024-05-01",
        "augmented_gate": {
            "action": "VETO",
            "max_weight_cap": 0.0,
            "veto_reasons": ["CSRC investigation"],
        },
        "quant_only_gate": {"action": "WATCH"},
        "expectations": {"regime_label": "VALUE_TRAP"},
        "valuation_haircut_pct": 100.0,
    }
    v_pass = {
        "instrument_id": "600519.SH",
        "symbol": "600519",
        "as_of": "2024-05-01",
        "augmented_gate": {"action": "PASS", "max_weight_cap": 1.0, "veto_reasons": []},
        "quant_only_gate": {"action": "PASS"},
        "expectations": {"regime_label": "FAIR"},
        "valuation_haircut_pct": 5.0,
    }
    res = export_fpe_trading_restrictions([v_veto, v_pass], as_of="2024-05-01")
    assert len(res["restrictions"]) == 1
    assert res["blacklist"] == ["600519.SH"]
    assert res["max_weight_caps"]["600519.SH"] == 0.0
    assert res["valuation_haircuts_pct"]["600519.SH"] == 100.0
    assert res["restrictions"][0]["gate_action"] == "VETO"
    assert res["restrictions"][0]["veto_reasons"] == ["CSRC investigation"]


def test_lixinger_pit_filter_handles_utc_vs_cst_timestamps() -> None:
    from equity_valuation_risk.providers.lixinger_provider import pit_filter_records

    # Published 2024-04-29 -> next_trading_day_open = 2024-04-30T09:30:00+08:00 (= 01:30:00Z)
    records = [{"reportDate": "2024-04-29", "id": 1}]
    # 02:00:00Z = 10:00:00+08:00 (AFTER 09:30+08:00) -> MUST be included
    assert len(pit_filter_records(records, "2024-04-30T02:00:00Z", strict_next_day=True)) == 1
    # 01:00:00Z = 09:00:00+08:00 (BEFORE 09:30+08:00) -> MUST be excluded
    assert len(pit_filter_records(records, "2024-04-30T01:00:00Z", strict_next_day=True)) == 0


def test_eastmoney_keep_pit_respects_intraday_utc_timestamp() -> None:
    from equity_valuation_risk.providers.eastmoney_provider import EastMoneyProvider

    prov = EastMoneyProvider(strict_next_day_pit=True)
    # Published 2024-04-29 -> next_trading_day_open = 2024-04-30T09:30:00+08:00 (= 01:30:00Z)
    assert prov._keep_pit("2024-04-29", "2023-12-31", "2024-04-30T01:00:00Z") is False
    assert prov._keep_pit("2024-04-29", "2023-12-31", "2024-04-30T02:00:00Z") is True


def test_base_rate_from_samples_ignores_non_finite_values() -> None:
    from equity_valuation_risk.core.expectations.base_rates import BaseRateDistribution

    dist = BaseRateDistribution.from_samples(
        sector_key="custom_test",
        display_name="Custom Test",
        samples=[-0.10, float("nan"), 0.05, float("inf"), 0.20, float("-inf")],
    )
    assert dist.sample_size == 3
    assert 0.0 <= dist.survival_probability(0.05) <= 1.0


def test_lixinger_fetch_ledger_preserves_intraday_as_of_for_strict_pit() -> None:
    from equity_valuation_risk.providers.lixinger_provider import LixingerProvider

    def fake_query(endpoint: str, params: dict) -> dict:
        if endpoint == "cn/company":
            return {"code": 1, "data": [{"stockCode": "600519", "name": "贵州茅台", "fsType": "non_financial"}]}
        if endpoint == "cn/company/fs/non_financial":
            return {
                "code": 1,
                "data": [
                    {
                        "date": "2023-12-31",
                        "reportDate": "2024-04-29",
                        "q.ps.oi.t": 1500e8,
                    }
                ],
            }
        return {"code": 1, "data": []}

    prov = LixingerProvider(query_fn=fake_query, strict_next_day_pit=True)
    # 01:00:00Z = 09:00+08:00 (before 09:30+08:00 open on 2024-04-30) -> must exclude
    ledger_pre = prov.fetch_ledger("600519", "2024-04-30T01:00:00Z")
    assert ledger_pre["periods"] == []
    # 02:00:00Z = 10:00+08:00 (after 09:30+08:00 open on 2024-04-30) -> must include
    ledger_post = prov.fetch_ledger("600519", "2024-04-30T02:00:00Z")
    assert len(ledger_post["periods"]) == 1


def test_ttl_cache_self_heals_on_corrupted_json() -> None:
    from equity_valuation_risk.providers.cache import TTLCache

    with TTLCache(":memory:") as cache:
        cache.set("k1", {"ok": True}, 60.0)
        cache.conn.execute("UPDATE api_cache SET payload_json = '{corrupt' WHERE cache_key = 'k1'")
        cache.conn.commit()
        assert cache.get("k1") is None
        # Verify corrupted row was evicted
        row = cache.conn.execute("SELECT 1 FROM api_cache WHERE cache_key = 'k1'").fetchone()
        assert row is None


def test_risk_monitor_ttl_cache_self_heals_corrupted_json() -> None:
    """risk_monitor TTLCache must evict corrupted JSON rows rather than crashing."""
    import time
    from equity_valuation_risk.risk_monitor.data.cache import TTLCache

    cache = TTLCache(":memory:")
    cache.conn.execute(
        "INSERT INTO api_cache (cache_key, payload_json, expires_at) VALUES (?, ?, ?)",
        ("corrupt_key", "{bad json", time.time() + 3600),
    )
    cache.conn.commit()
    assert cache.get("corrupt_key") is None
    row = cache.conn.execute("SELECT 1 FROM api_cache WHERE cache_key = ?", ("corrupt_key",)).fetchone()
    assert row is None
    cache.close()


def test_fpe_write_json_rejects_nan(tmp_path: Path, monkeypatch) -> None:
    """write_fpe_restrictions_json must reject NaN/Inf via allow_nan=False."""
    import pytest
    import equity_valuation_risk.exporters.fpe_restrictions as fpe_mod

    monkeypatch.setattr(
        fpe_mod,
        "export_fpe_trading_restrictions",
        lambda verdicts, as_of=None: {"bad": float("nan")},
    )
    out = tmp_path / "fpe_nan.json"
    with pytest.raises(ValueError):
        fpe_mod.write_fpe_restrictions_json([], out)


def test_providers_fail_closed_on_malformed_pit_dates() -> None:
    """Malformed upstream dates must fail-closed instead of crashing providers."""
    from equity_valuation_risk.providers.eastmoney_provider import EastMoneyProvider
    from equity_valuation_risk.providers.lixinger_provider import LixingerProvider, pit_filter_records

    kept = pit_filter_records(
        [
            {"reportDate": "not-a-date"},
            {"reportDate": "2025-02-30"},
            {"reportDate": "2025-04-29"},
        ],
        as_of_date="2025-05-01T09:30:00+08:00",
        strict_next_day=True,
    )
    assert len(kept) == 1
    assert kept[0]["reportDate"] == "2025-04-29"

    em = EastMoneyProvider(strict_next_day_pit=True)
    assert em._keep_pit("not-a-date", "2025-03-31", "2025-05-01") is False
    assert em._keep_pit("2025-02-30", "2025-03-31", "2025-05-01") is False

    lx_row = LixingerProvider._parse_fs_row(
        {"date": "2025-03-31", "reportDate": "invalid-dt"},
        as_of="2025-05-01",
    )
    assert lx_row["known_at"] == ""

    em_row = em._parse_merged_row({"REPORT_DATE": "2025-03-31", "NOTICE_DATE": "2025-02-30"})
    assert em_row["known_at"] == ""


def test_normalize_cn_symbol_rejects_empty_and_non_digit() -> None:
    """Empty, whitespace, or non-digit symbols must raise ValueError instead of '000000.SZ'."""
    import pytest
    from equity_valuation_risk.providers.protocol import normalize_cn_symbol

    for bad in ("", "   ", "AAPL", "SH", ".SZ", "1234567"):
        with pytest.raises(ValueError):
            normalize_cn_symbol(bad)
    assert normalize_cn_symbol("CN:600519") == ("600519", "600519.SH", "SH600519")
    assert normalize_cn_symbol("920001") == ("920001", "920001.BJ", "BJ920001")


def test_mcp_export_fpe_deduplicates_fail_closed() -> None:
    """Duplicate instrument_ids in MCP evr_export_fpe_restrictions must fail-closed."""
    from equity_valuation_risk.agent_bridge.mcp_tools import evr_export_fpe_restrictions

    res = evr_export_fpe_restrictions(
        [
            {"instrument_id": "CN:600519", "symbol": "600519.SH", "augmented_gate": {"action": "PASS", "max_weight_cap": 1.0, "veto_reasons": [], "warnings": []}},
            {"instrument_id": "CN:600519", "symbol": "600519.SH", "augmented_gate": {"action": "VETO", "max_weight_cap": 0.0, "veto_reasons": ["CSRC filing"], "warnings": []}},
        ]
    )
    assert res["total_evaluated"] == 1
    assert res["blocked_ids"] == ["CN:600519"]
    assert res["cleared_ids"] == []
    assert len(res["restricted_instruments"]) == 1
    assert res["restricted_instruments"][0]["action"] == "BLOCK_BUY"
    assert res["restricted_instruments"][0]["max_weight_cap"] == 0.0
