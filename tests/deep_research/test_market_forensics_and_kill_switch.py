"""Comprehensive tests for market_forensics (CN/HK/US + Off-BS + Whitelist) and kill_switch."""

from __future__ import annotations

import json
from typing import Any

import pytest

from equity_valuation_risk.common.paths import deep_research_rules_dir
from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.verdict import GateAction, GateResult
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.market_forensics import (
    WHITELIST_REASON_CASH_POOL,
    evaluate_market_and_offbs_forensics,
)


def _period(
    year: int,
    *,
    revenue: float = 1000.0,
    net_profit_parent: float = 120.0,
    ocf: float = 140.0,
    capex: float = 30.0,
    monetary_funds: float = 500.0,
    interest_income: float = 10.0,
    interest_expense: float = 8.0,
    short_term_debt: float = 100.0,
    long_term_debt: float = 100.0,
    accounts_receivable: float = 100.0,
    other_receivables: float = 10.0,
    prepayments: float = 10.0,
    goodwill: float = 20.0,
    total_assets: float = 2000.0,
    parent_equity: float = 1000.0,
    extra: dict[str, Any] | None = None,
) -> FinancialPeriod:
    p = FinancialPeriod(
        report_period=f"{year}-12-31",
        published_date=f"{year + 1}-04-15",
        known_at=f"{year + 1}-04-15",
        revenue=revenue,
        net_profit_parent=net_profit_parent,
        ocf=ocf,
        capex=capex,
        monetary_funds=monetary_funds,
        cash_and_equivalents_end=monetary_funds,
        interest_income=interest_income,
        interest_expense=interest_expense,
        short_term_debt=short_term_debt,
        long_term_debt=long_term_debt,
        accounts_receivable=accounts_receivable,
        other_receivables=other_receivables,
        prepayments=prepayments,
        goodwill=goodwill,
        total_assets=total_assets,
        parent_equity=parent_equity,
    )
    if extra:
        for k, v in extra.items():
            setattr(p, k, v)
    return p


def _ledger(
    *,
    symbol: str = "600690.SH",
    name: str = "Test Co",
    market: str = "CN",
    as_of: str = "2026-12-16",
    periods: list[FinancialPeriod] | None = None,
    governance: GovernanceSnapshot | None = None,
    market_data: MarketSnapshot | None = None,
    extra: dict[str, Any] | None = None,
) -> CanonicalFinancialLedger:
    led = CanonicalFinancialLedger(
        instrument_id=f"{market}:{symbol}",
        symbol=symbol,
        name=name,
        market=market,
        as_of=as_of,
        periods=periods if periods is not None else [_period(2023), _period(2024), _period(2025)],
        governance=governance or GovernanceSnapshot(),
        market_data=market_data,
    )
    if extra:
        for k, v in extra.items():
            setattr(led, k, v)
    return led


# ---------------------------------------------------------------------------
# 1. Versioned JSON Rule Config Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected_market", "expected_ids"),
    [
        ("market_rules_cn.json", "CN", {"cn_001", "cn_002", "cn_003", "cn_004"}),
        ("market_rules_hk.json", "HK", {"hk_001", "hk_002", "hk_003", "hk_004"}),
        ("market_rules_us.json", "US", {"us_001", "us_002", "us_003", "us_004"}),
    ],
)
def test_market_rule_json_configs_valid(
    filename: str, expected_market: str, expected_ids: set[str]
) -> None:
    path = deep_research_rules_dir() / filename
    assert path.exists(), f"Missing {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["market"] == expected_market
    assert data["rules_version"] == "3.1.0"
    assert set(data["rules"].keys()) == expected_ids


# ---------------------------------------------------------------------------
# 2. CN Market Rules (including CR Sanjiu / Kunyao earnout clock)
# ---------------------------------------------------------------------------


def test_cn_cr_sanjiu_goodwill_earnout_clock() -> None:
    p2024 = _period(2024, goodwill=280.0, parent_equity=1000.0)
    p2025 = _period(
        2025,
        goodwill=320.0,  # 32% of equity (> 25%)
        parent_equity=1000.0,
        extra={"ma_earnout_end_year": 2026},
    )
    led = _ledger(symbol="000999.SZ", name="华润三九", market="CN", periods=[p2024, p2025])
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["market"] == "CN"
    assert res["action"] == "REDUCE"
    cn002 = [f for f in res["active_flags"] if f["rule_id"] == "cn_002"]
    assert len(cn002) == 1
    assert cn002[0]["severity"] == "high"
    assert cn002[0]["evidence"]["goodwill_to_equity"] == pytest.approx(0.32, abs=1e-4)


def test_cn_related_party_occupation_and_st_veto() -> None:
    gov = GovernanceSnapshot(is_st=True, delist_risk_flags=["*ST财务类退市风险"])
    p2025 = _period(2025, other_receivables=350.0, total_assets=2000.0)  # 17.5% > 15%
    led = _ledger(symbol="000001.SZ", market="CN", periods=[_period(2024), p2025], governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["action"] == "VETO"
    ids = {f["rule_id"] for f in res["active_flags"]}
    assert {"cn_001", "cn_003"}.issubset(ids)


def test_cn_refinancing_dilution_and_pledge() -> None:
    gov = GovernanceSnapshot(pledge_ratio_pct=55.0, major_holder_reduction_pct=6.5)
    gov.refinancing_count_3y = 3
    led = _ledger(symbol="300001.SZ", market="CN", governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["action"] == "REDUCE"
    ids = {f["rule_id"] for f in res["active_flags"]}
    assert "cn_004" in ids


# ---------------------------------------------------------------------------
# 3. HK Market Rules (Rights-Issue VETO + Debt-Funded Dividend Reuse)
# ---------------------------------------------------------------------------


def test_hk_rights_issue_and_consolidation_veto() -> None:
    gov = GovernanceSnapshot()
    gov.rights_issue_discount_pct = 0.45
    gov.share_consolidation_count_3y = 1
    led = _ledger(symbol="01234.HK", name="HK Trap Co", market="HK", governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["market"] == "HK"
    assert res["action"] == "VETO"
    hk001 = [f for f in res["active_flags"] if f["rule_id"] == "hk_001"]
    assert len(hk001) == 1
    assert hk001[0]["severity"] == "critical"
    assert hk001[0]["action"] == "VETO"


def test_hk_tunneling_and_sfc_concentration() -> None:
    gov = GovernanceSnapshot()
    gov.sfc_high_concentration_warning = True
    gov.connected_transaction_to_revenue = 0.28
    mkt = MarketSnapshot(as_of="2026-12-16", price=1.2, shares_outstanding=1e8, market_cap=1.2e8, adv_20d=250_000.0)
    led = _ledger(symbol="09999.HK", market="HK", governance=gov, market_data=mkt)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["action"] == "VETO"
    ids = {f["rule_id"] for f in res["active_flags"]}
    assert {"hk_002", "hk_003"}.issubset(ids)


def test_hk_004_reuses_evaluate_dividend_quality_for_debt_funded_dividend() -> None:
    # 2 consecutive years of negative FCF (ocf=40, capex=90 -> fcf=-50) while paying dividends & growing debt
    p2023 = _period(
        2023,
        ocf=100.0,
        capex=60.0,
        net_profit_parent=80.0,
        short_term_debt=100.0,
        long_term_debt=200.0,
        extra={"cash_dividends_paid": 50.0},
    )
    p2024 = _period(
        2024,
        ocf=40.0,
        capex=90.0,
        net_profit_parent=70.0,
        short_term_debt=150.0,
        long_term_debt=250.0,
        extra={"cash_dividends_paid": 55.0},
    )
    p2025 = _period(
        2025,
        ocf=30.0,
        capex=100.0,
        net_profit_parent=65.0,
        short_term_debt=200.0,
        long_term_debt=350.0,
        extra={"cash_dividends_paid": 60.0},
    )
    led = _ledger(symbol="00888.HK", market="HK", periods=[p2023, p2024, p2025])
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["dividend_quality_report"] is not None
    assert res["action"] == "VETO"
    hk004_flags = [f for f in res["active_flags"] if f["rule_id"] == "hk_004"]
    assert any(f["evidence"]["dividend_alert_code"] == "financing_funded_dividend" for f in hk004_flags)


# ---------------------------------------------------------------------------
# 4. US Market Rules (NT 10-K VETO, Non-GAAP/SBC, Short-Seller, SaaS cRPO)
# ---------------------------------------------------------------------------


def test_us_nt_10k_veto() -> None:
    gov = GovernanceSnapshot()
    gov.sec_nt_10k_flag = True
    led = _ledger(symbol="SMCI", name="Super Micro", market="US", governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["market"] == "US"
    assert res["action"] == "VETO"
    us002 = [f for f in res["active_flags"] if f["rule_id"] == "us_002"]
    assert len(us002) == 1
    assert us002[0]["severity"] == "critical"
    assert us002[0]["action"] == "VETO"


def test_us_sbc_short_seller_and_saas_crpo_divergence() -> None:
    gov = GovernanceSnapshot()
    gov.short_seller_report_unrebutted = True
    p2024 = _period(
        2024,
        revenue=1000.0,
        accounts_receivable=200.0,
        extra={"crpo": 1000.0, "unbilled_ar": 40.0},
    )
    p2025 = _period(
        2025,
        revenue=1300.0,  # +30% YoY
        net_profit_parent=-50.0,
        ocf=200.0,
        accounts_receivable=250.0,
        extra={
            "sbc": 250.0,  # 19.2% of revenue, 125% of OCF
            "non_gaap_net_income": 200.0,
            "crpo": 1050.0,  # +5% YoY -> rev_yoy - crpo_yoy = 25% >= 15%
            "unbilled_ar": 95.0,  # 38% of AR >= 30%
        },
    )
    led = _ledger(symbol="SAAS", market="US", periods=[p2024, p2025], governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["action"] == "REDUCE"
    ids = {f["rule_id"] for f in res["active_flags"]}
    assert {"us_001", "us_003", "us_004"}.issubset(ids)


# ---------------------------------------------------------------------------
# 5. Off-BS & Governance Killer Rules
# ---------------------------------------------------------------------------


def test_offbs_and_governance_killer_rules() -> None:
    gov = GovernanceSnapshot()
    gov.prior_auditor_tier = "Big4"
    gov.current_auditor_tier = "Tier3"
    gov.cfo_turnover_24m = 2

    p2024 = _period(
        2024,
        net_profit_parent=100.0,
        parent_equity=750.0,
        extra={
            "minority_equity": 250.0,  # 25% of 1000
            "minority_profit": 3.0,  # 2.9% of 103
            "notes_payable": 100.0,
            "accounts_payable": 100.0,
            "cogs": 1000.0,  # ratio 0.20
            "cip": 200.0,
            "fixed_assets": 600.0,
        },
    )
    p2025 = _period(
        2025,
        net_profit_parent=100.0,
        parent_equity=700.0,
        extra={
            "minority_equity": 300.0,  # 30% of 1000
            "minority_profit": 2.0,  # 1.96% of 102
            "notes_payable": 250.0,
            "accounts_payable": 200.0,
            "cogs": 1000.0,  # ratio 0.45 (+25pct YoY >= 20pct)
            "cip": 300.0,
            "fixed_assets": 600.0,  # 50% > 40%
        },
    )
    led = _ledger(symbol="600123.SH", market="CN", periods=[p2024, p2025], governance=gov)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    by_id = {f["rule_id"]: f for f in res["active_flags"]}
    assert by_id["offbs_001"]["severity"] == "high"
    assert by_id["offbs_002"]["severity"] == "high"
    assert by_id["offbs_003"]["severity"] == "high"
    assert by_id["gov_001"]["severity"] == "high"
    assert by_id["gov_002"]["severity"] == "critical"
    assert res["action"] == "VETO"


# ---------------------------------------------------------------------------
# 6. Haier / Dongpeng Anti-False-Positive Whitelist Exemption
# ---------------------------------------------------------------------------


def test_haier_cross_border_cash_pool_whitelist_exemption() -> None:
    # Net cash > 0 (cash=550, debt=250), 3Y OCF/NI >= 1.0, implied cash yield ~2.2% (>=1.2%), overseas=52% (>=35%)
    periods = [
        _period(
            yr,
            net_profit_parent=150.0,
            ocf=180.0,
            monetary_funds=550.0,
            interest_income=12.0,
            interest_expense=7.0,
            short_term_debt=200.0,
            long_term_debt=50.0,
            extra={"overseas_revenue_ratio": 0.52},
        )
        for yr in (2023, 2024, 2025)
    ]
    led = _ledger(symbol="600690.SH", name="海尔智家", market="CN", periods=periods)
    qoe_with_st_debt = {
        "red_flags": [
            {
                "rule_id": "fq_debt_001",
                "severity": "high",
                "category": "liability_structure",
                "title": "短债对现金压力偏高",
                "description": "ShortDebt/Cash elevated",
            }
        ]
    }
    res = evaluate_market_and_offbs_forensics(led, qoe_result=qoe_with_st_debt, decision_at="2026-12-16")

    assert res["whitelist_evaluation"]["eligible"] is True
    assert res["whitelist_evaluation"]["whitelist_reason"] == WHITELIST_REASON_CASH_POOL
    assert res["action"] == "PASS"
    assert len(res["active_flags"]) == 0
    assert len(res["whitelisted_flags"]) == 1
    assert res["whitelisted_flags"][0]["severity"] == "info"
    assert res["whitelisted_flags"][0]["whitelist_reason"] == WHITELIST_REASON_CASH_POOL

    # Verify KillSwitch also exempts cash-debt-only EVR gate & FQE flag
    evr_gate = GateResult(
        action=GateAction.REDUCE,
        max_weight_cap=0.02,
        fragility_score=45.0,
        band="HIGH",
        veto_reasons=[],
        warnings=["Cash-debt paradox warning"],
        triggered_rules=["CASH_DEBT_PARADOX_RESONANCE"],
        combo_triggers=[],
    )
    ks = aggregate_kill_switch(
        evr_gate=evr_gate,
        fqe_verdict={"verdict": {"grade": "B"}, "red_flags": qoe_with_st_debt["red_flags"]},
        market_forensics=res,
    )
    assert ks["action"] == "PASS"
    assert len(ks["whitelisted_info"]) >= 2
    assert all(
        item["whitelist_reason"] == WHITELIST_REASON_CASH_POOL for item in ks["whitelisted_info"]
    )


def test_dongpeng_low_cost_short_debt_spread_whitelist() -> None:
    # Domestic beverage (overseas=0.02), net cash > 0, OCF/NI > 1.2, cash yield = 2.4%, short debt cost = 1.8%
    periods = [
        _period(
            yr,
            net_profit_parent=200.0,
            ocf=260.0,
            monetary_funds=600.0,
            interest_income=14.4,  # 2.4% yield
            interest_expense=3.6,  # 1.8% debt cost on 200 debt
            short_term_debt=200.0,
            long_term_debt=0.0,
            extra={"overseas_revenue_ratio": 0.02},
        )
        for yr in (2023, 2024, 2025)
    ]
    led = _ledger(symbol="605499.SH", name="东鹏饮料", market="CN", periods=periods)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")

    assert res["whitelist_evaluation"]["eligible"] is True
    assert res["whitelist_evaluation"]["metrics"]["low_cost_short_debt_spread"] is True


def test_whitelist_rejected_when_cash_yield_too_low() -> None:
    # Implied cash yield = 0.4% (< 1.2%): must NOT qualify for whitelist
    periods = [
        _period(
            yr,
            net_profit_parent=150.0,
            ocf=180.0,
            monetary_funds=500.0,
            interest_income=2.0,  # 0.4%
            short_term_debt=200.0,
            long_term_debt=0.0,
            extra={"overseas_revenue_ratio": 0.50},
        )
        for yr in (2023, 2024, 2025)
    ]
    led = _ledger(symbol="600999.SH", market="CN", periods=periods)
    res = evaluate_market_and_offbs_forensics(led, decision_at="2026-12-16")
    assert res["whitelist_evaluation"]["eligible"] is False


# ---------------------------------------------------------------------------
# 7. KillSwitch Precedence (VETO > REDUCE > WATCH > PASS)
# ---------------------------------------------------------------------------


def test_kill_switch_precedence_veto_over_reduce_watch_pass() -> None:
    # PASS when all clean
    ks_pass = aggregate_kill_switch(
        evr_gate={"action": "PASS", "veto_reasons": [], "warnings": [], "triggered_rules": []},
        forensics_gate={"gate_action": "PASS", "veto_reasons": [], "combo_triggers": []},
        fqe_verdict={"verdict": {"grade": "A"}, "red_flags": []},
        quarterly_drift={"status": "ON_TRACK"},
        market_forensics={"action": "PASS", "active_flags": [], "whitelisted_flags": []},
    )
    assert ks_pass["action"] == "PASS"

    # WATCH beats PASS
    ks_watch = aggregate_kill_switch(
        evr_gate={"action": "PASS"},
        fqe_verdict={"verdict": {"grade": "C"}, "red_flags": []},
        quarterly_drift={"status": "WATCH", "warnings": ["Margin compressed 80bps"]},
    )
    assert ks_watch["action"] == "WATCH"
    assert len(ks_watch["warnings"]) >= 2

    # REDUCE beats WATCH
    ks_reduce = aggregate_kill_switch(
        evr_gate={"action": "WATCH", "warnings": ["Mild receivables uptick"]},
        forensics_gate={"gate_action": "REDUCE", "combo_triggers": ["working_capital_deterioration_combo"]},
        quarterly_drift={"status": "WATCH", "warnings": ["Slight volume miss"]},
    )
    assert ks_reduce["action"] == "REDUCE"
    assert len(ks_reduce["reduce_reasons"]) >= 1

    # VETO beats REDUCE and WATCH
    ks_veto = aggregate_kill_switch(
        evr_gate={"action": "WATCH", "warnings": ["Minor warning"]},
        forensics_gate={"gate_action": "REDUCE", "combo_triggers": ["working_capital_deterioration_combo"]},
        risk_monitor_report={
            "security_assessments": [
                {
                    "security_id": "SMCI",
                    "action": "Exclude",
                    "max_severity": "P0",
                    "triggered_alerts": [
                        {"rule_id": "RM_SEC_NT", "severity": "P0", "message": "SEC Form NT 10-K filed"}
                    ],
                }
            ]
        },
        market_forensics={
            "action": "VETO",
            "active_flags": [
                {
                    "rule_id": "us_002",
                    "severity": "critical",
                    "action": "VETO",
                    "title": "SEC NT 10-K late filing",
                }
            ],
            "whitelisted_flags": [],
        },
    )
    assert ks_veto["action"] == "VETO"
    assert len(ks_veto["veto_reasons"]) == 2
    assert ks_veto["source_breakdown"]["risk_monitor_report"]["action"] == "VETO"
    assert ks_veto["source_breakdown"]["market_forensics"]["action"] == "VETO"
    assert ks_veto["source_breakdown"]["forensics_gate"]["action"] == "REDUCE"
    assert ks_veto["source_breakdown"]["evr_gate"]["action"] == "WATCH"
