"""Regression tests for v3.1.3 systemic cross-module hardening guards."""

from __future__ import annotations

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.portfolio_overlay import infer_macro_buckets
from equity_valuation_risk.deep_research.source_authority import (
    SourceAuthorityTier,
    classify_source_url,
)
from equity_valuation_risk.presentation.research_memo import render_research_memo


def _base_periods() -> list[dict]:
    return [
        {
            "period": "2023-12-31",
            "revenue": 1000.0,
            "net_income": 120.0,
            "operating_profit": 140.0,
            "operating_cash_flow": 130.0,
            "capex": 30.0,
            "cash": 300.0,
            "total_debt": 200.0,
            "short_term_debt": 50.0,
            "equity": 800.0,
            "total_assets": 1400.0,
            "total_liabilities": 600.0,
            "diluted_shares": 100.0,
        },
        {
            "period": "2024-12-31",
            "revenue": 1100.0,
            "net_income": 130.0,
            "operating_profit": 150.0,
            "operating_cash_flow": 140.0,
            "capex": 30.0,
            "cash": 320.0,
            "total_debt": 200.0,
            "short_term_debt": 50.0,
            "equity": 900.0,
            "total_assets": 1500.0,
            "total_liabilities": 600.0,
            "diluted_shares": 100.0,
        },
        {
            "period": "2025-12-31",
            "revenue": 1200.0,
            "net_income": 140.0,
            "operating_profit": 160.0,
            "operating_cash_flow": 150.0,
            "capex": 30.0,
            "cash": 350.0,
            "total_debt": 200.0,
            "short_term_debt": 50.0,
            "equity": 1000.0,
            "total_assets": 1600.0,
            "total_liabilities": 600.0,
            "diluted_shares": 100.0,
        },
    ]


def test_restricted_cash_deducted_for_short_term_debt_wall() -> None:
    periods = _base_periods()
    # Nominal cash (250) > short_term_debt (200), but 180 is restricted -> usable cash 70 < 200.
    periods[-1].update(
        {
            "cash": 250.0,
            "restricted_cash": 180.0,
            "total_debt": 260.0,
            "short_term_debt": 200.0,
        }
    )
    res = evaluate_fqe({"company": "RestrictedCashCo", "as_of_date": "2026-04-15", "periods": periods})
    rule_ids = {rf["rule_id"] for rf in res["red_flags"]["red_flags"]}
    assert "fq_debt_002" in rule_ids


def test_equity_dilution_guard_escalates_to_reduce() -> None:
    periods = _base_periods()
    periods[-1]["diluted_shares"] = 127.0  # +27% all-stock M&A dilution
    res = evaluate_fqe({"company": "DiluteCo", "as_of_date": "2026-04-15", "periods": periods})
    dil_flags = [rf for rf in res["red_flags"]["red_flags"] if rf["rule_id"] == "fq_dil_001"]
    assert dil_flags and dil_flags[0]["severity"] == "high"
    assert res["verdict"]["scores"]["overall"] <= 0.62
    ks = aggregate_kill_switch(fqe_verdict={"verdict": res["verdict"], "red_flags": res["red_flags"]["red_flags"]})
    assert ks["action"] == "REDUCE"


def test_material_impairment_guard_escalates_to_reduce() -> None:
    periods = _base_periods()
    periods[-1]["asset_impairment_loss"] = 120.0  # >50% of profit base and >10% of equity
    res = evaluate_fqe({"company": "ImpairCo", "as_of_date": "2026-04-15", "periods": periods})
    imp_flags = [rf for rf in res["red_flags"]["red_flags"] if rf["rule_id"] == "fq_imp_001"]
    assert imp_flags and imp_flags[0]["severity"] == "high"
    assert res["verdict"]["scores"]["overall"] <= 0.60
    ks = aggregate_kill_switch(fqe_verdict={"verdict": res["verdict"], "red_flags": res["red_flags"]["red_flags"]})
    assert ks["action"] == "REDUCE"


def test_counterparty_concentration_guard() -> None:
    periods = _base_periods()
    periods[-1]["top5_supplier_ratio"] = 0.76
    res = evaluate_fqe({"company": "ConcCo", "as_of_date": "2026-04-15", "periods": periods})
    conc_flags = [rf for rf in res["red_flags"]["red_flags"] if rf["rule_id"] == "fq_conc_001"]
    assert conc_flags and conc_flags[0]["severity"] == "medium"


def test_bridge_includes_perpetual_bonds_and_forwards_new_fields() -> None:
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600000.SH",
        symbol="600000.SH",
        name="BridgeTestCo",
        periods=[
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-03-30",
                known_at="2026-03-30",
                revenue=1000.0,
                net_profit_parent=100.0,
                ocf=120.0,
                short_term_debt=50.0,
                long_term_debt=100.0,
                perpetual_bonds=80.0,
                diluted_shares=500.0,
                asset_impairment_loss=25.0,
                top5_supplier_ratio=0.72,
            )
        ],
    )
    facts = ledger_to_fqe_facts(ledger, decision_at="2026-04-15")
    p = facts["periods"][-1]
    assert p["total_debt"] == 230.0
    assert p["diluted_shares"] == 500.0
    assert p["asset_impairment_loss"] == 25.0
    assert p["top5_supplier_ratio"] == 0.72


def test_kill_switch_downgrades_limited_scope_evr_pass_to_watch() -> None:
    ks = aggregate_kill_switch(
        evr_gate={
            "action": "PASS",
            "max_weight_cap": 0.05,
            "triggered_rules": [],
            "veto_reasons": [],
            "warnings": [],
        }
    )
    assert ks["action"] == "WATCH"
    assert any("limited_scope" in w for w in ks["warnings"])


def test_macro_buckets_cover_cn_hk_us_taxonomies() -> None:
    cases = [
        ("电讯", "HK", "中国铁塔", "00788"),
        ("媒体及娱乐", "HK", "腾讯音乐-SW", "01698"),
        ("资讯科技器材", "HK", "瑞声科技", "02018"),
        ("工用运输", "HK", "青岛港", "06198"),
        ("家庭电器及用品", "HK", "海尔智家", "06690"),
        ("电气设备-电源设备-储能设备", "CN", "宁德时代", "300750.SZ"),
        ("基础化工-化学原料-聚氨酯", "CN", "万华化学", "600309.SH"),
        ("信息技术", "US", "赛富时", "CRM"),
        ("通讯服务", "US", "威瑞森通信", "VZ"),
        ("", "US", "Amrize Ltd", "AMRZ"),
        ("", "US", "Nutrien Ltd.", "NTR"),
        ("", "US", "Diamondback Energy", "FANG"),
    ]
    for ind, mkt, name, tk in cases:
        buckets = infer_macro_buckets(ind, mkt, company_name=name, ticker=tk)
        assert buckets, f"Expected non-empty macro bucket for {tk} ({ind})"


def test_source_authority_demotes_gelonghui_and_reprint_portals() -> None:
    for url in (
        "https://www.gelonghui.com/p/123456",
        "https://news.futunn.com/post/999",
        "https://www.aastocks.com/tc/stocks/news/aafn-con/123",
        "https://finance.yahoo.com/news/test-article.html",
    ):
        c = classify_source_url(url)
        assert c.tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY, f"{url} -> {c.tier}"


def test_research_memo_uses_valuation_reverse_dcf_fallback_and_preserves_zero() -> None:
    md_fallback = render_research_memo(
        subject={"ticker": "300750.SZ", "name": "宁德时代"},
        evr_verdict={
            "archetype": "INDUSTRIAL",
            "augmented_gate": {"action": "WATCH", "max_weight_cap": 0.5, "fragility_score": 40, "band": "YELLOW"},
            "normalized_financials": {"clean_roic": 0.22},
            "expectations": {"implied_5y_fcf_cagr": None},
        },
        valuation_summary={"reverse_dcf": {"implied_revenue_cagr": -0.1702}},
    )
    assert "-17.0%" in md_fallback

    md_zero = render_research_memo(
        subject={"ticker": "ZERO", "name": "ZeroGrowthCo"},
        evr_verdict={
            "archetype": "INDUSTRIAL",
            "augmented_gate": {"action": "PASS", "max_weight_cap": 1.0, "fragility_score": 20, "band": "GREEN"},
            "normalized_financials": {"clean_roic": 0.15},
            "expectations": {"implied_5y_fcf_cagr": None, "implied_growth_rate": 0.0, "implied_cagr": 0.12},
        },
    )
    assert "| 市场隐含增长率 (Reverse DCF) | 0.0% |" in md_zero
