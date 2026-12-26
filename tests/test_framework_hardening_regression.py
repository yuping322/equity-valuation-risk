"""Comprehensive regression suite for framework hardening & multi-angle bug fixes.

Covers all systemic framework primitives (`common/numerics.py`) and every verified
Critical/High/Medium defect fixed across Valuation, Forensics, Core Gate/Periods,
Providers/Screener/PIT, Risk Monitor, Earnings, Presentation, and Deep Research.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace


from equity_valuation_risk.common.numerics import (
    atomic_write_json,
    finite_float,
    first_finite,
    is_annual_period_tag,
    parse_update_flag,
    safe_div,
    strict_json_dumps,
    strip_exchange_suffix,
)


# ---------------------------------------------------------------------------
# 1. Framework Primitives (common/numerics.py)
# ---------------------------------------------------------------------------
def test_framework_numerics_primitives(tmp_path: Path) -> None:
    # Rejects bool, NaN, Inf, garbage; preserves 0.0
    assert finite_float(0.0) == 0.0
    assert finite_float(True) is None
    assert finite_float(False) is None
    assert finite_float(float("nan")) is None
    assert finite_float(float("inf")) is None
    assert finite_float("N/A") is None
    assert first_finite(0.0, 500.0) == 0.0
    assert first_finite(None, float("nan"), 0.0, 10.0) == 0.0
    assert safe_div(10.0, 0.0) is None
    assert safe_div(-50.0, -100.0, abs_denom=True) == -0.5

    # update_flag handles float & float-strings
    assert parse_update_flag("1.0") == 1
    assert parse_update_flag(1.0) == 1
    assert parse_update_flag("0.0") == 0
    assert parse_update_flag(None) == 0

    # Annual period tag handles FY / annual / non-Dec-31 FYE
    assert is_annual_period_tag("annual", "2024-12-31") is True
    assert is_annual_period_tag("FY", "2024-09-28") is True
    assert is_annual_period_tag("Q3", "2024-09-30") is False
    assert is_annual_period_tag("", "2024-09-28", fiscal_year_end_month=9) is True

    # Exchange suffix stripping preserves US share-class dots
    assert strip_exchange_suffix("BRK.B") == "BRK.B"
    assert strip_exchange_suffix("600519.SH") == "600519"
    assert strip_exchange_suffix("00700.HK") == "00700"

    # Strict RFC-8259 JSON & atomic write
    raw = strict_json_dumps({"a": float("nan"), "b": float("inf"), "c": 1.5})
    assert "NaN" not in raw and "Infinity" not in raw
    assert json.loads(raw) == {"a": None, "b": None, "c": 1.5}

    out = tmp_path / "atomic.json"
    atomic_write_json(out, {"ok": True, "bad": float("nan")})
    assert json.loads(out.read_text(encoding="utf-8")) == {"ok": True, "bad": None}


# ---------------------------------------------------------------------------
# 2. Valuation Engine & Analytics
# ---------------------------------------------------------------------------
def test_valuation_cross_currency_missing_fx_blocks_target_price() -> None:
    from equity_valuation_risk.valuation.core.engine import (
        Issues,
        compute_market_outputs,
    )

    issues = Issues()
    out = compute_market_outputs(
        meta={"currency": "USD"},
        shares={"diluted": 10.0},
        market={"current_price": 15.0, "trading_currency": "HKD", "fx_to_valuation": None},
        weighted_equity=1000.0,
        issues=issues,
    )
    assert out["target_price"] is None
    assert out["upside"] is None
    assert any("fx_to_valuation" in e for e in issues.errors)


def test_valuation_dcf_aborts_when_terminal_growth_ge_wacc() -> None:
    from equity_valuation_risk.valuation.core.engine import Issues, calc_dcf

    issues = Issues()
    res = calc_dcf(
        {"revenue": 100.0, "ebit": 20.0},
        {"cash": 10.0, "total_debt": 20.0},
        {"wacc": 0.08, "terminal_growth": 0.08, "revenue_growth": [0.05] * 5, "ebit_margin": [0.2] * 5},
        issues,
    )
    assert res["enterprise_value"] is None
    assert res["equity_value"] is None
    assert res["terminal_share"] is None
    assert issues.errors


def test_valuation_build_projections_rejects_percent_tax_rate() -> None:
    from equity_valuation_risk.valuation.core.engine import Issues, build_projections

    issues = Issues()
    build_projections(
        {"revenue": 100.0, "ebit": 20.0},
        {"projection_years": 2, "revenue_growth": [0.1, 0.1], "ebit_margin": [0.2, 0.2], "tax_rate": 25},
        issues,
    )
    assert any("tax_rate" in e for e in issues.errors)


def test_valuation_eval_dcf_per_share_preserves_negative_margin_and_guards_none() -> None:
    from equity_valuation_risk.valuation.core.analytics import _eval_dcf_per_share
    from equity_valuation_risk.valuation.core.engine import Issues, calc_dcf

    fin = {"revenue": 100.0, "ebit": -10.0}
    bs = {"cash": 50.0, "total_debt": 10.0}
    assump = {
        "projection_years": 2,
        "revenue_growth": None,
        "ebit_margin": [-0.10, -0.10],
        "wacc": 0.10,
        "terminal_growth": 0.02,
        "da_pct_revenue": 0.05,
        "capex_pct_revenue": 0.05,
        "nwc_pct_revenue": 0.0,
    }
    # Should not crash on revenue_growth=None
    val = _eval_dcf_per_share(fin, bs, assump, 10.0, calc_dcf, Issues, override_growth_shift=0.0, override_margin_shift=0.0)
    direct = calc_dcf(fin, bs, {**assump, "revenue_growth": [0.05, 0.05]}, Issues())
    expected = round(direct["equity_value"] / 10.0, 6) if direct["equity_value"] is not None else None
    assert val is None or round(val, 6) == expected


# ---------------------------------------------------------------------------
# 3. Forensics, Core Gate & Expectations
# ---------------------------------------------------------------------------
def test_forensics_empty_signals_not_pass_and_mitigants_clamped() -> None:
    from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
    from equity_valuation_risk.forensics.engine.scoring import (
        _num,
        clamp,
        compute_fragility_score,
        score_ocf_ni_quadrant,
    )

    _, sc_empty, det_empty = compute_fragility_score({"signals": {}})
    gate = build_forensics_gate({"signals": {}}, sc_empty, det_empty)
    assert gate["gate_action"] != "PASS"

    assert _num({"x": True}, "x") is None
    assert _num({"x": float("inf")}, "x") is None
    assert clamp(float("nan"), 0.0, 100.0) == 0.0
    assert score_ocf_ni_quadrant(ocf=0.0, net_income=-10.0) >= 95.0

    # Mitigants credit clamped to [0, 25]
    _, sc_neg, _ = compute_fragility_score({"signals": {"sloan_accrual_ratio_pct": 5.0}, "mitigants": {"credit": -50.0}})
    _, sc_zero, _ = compute_fragility_score({"signals": {"sloan_accrual_ratio_pct": 5.0}, "mitigants": {"credit": 0.0}})
    assert sc_neg == sc_zero
    _, sc_huge, _ = compute_fragility_score({"signals": {"sloan_accrual_ratio_pct": 12.0}, "mitigants": {"credit": 500.0}})
    assert sc_huge > 0.0


def test_forensics_peer_norm_and_graph_handle_bad_inputs() -> None:
    from equity_valuation_risk.forensics.engine.graph import build_scorecard
    from equity_valuation_risk.forensics.engine.peer_norm import (
        apply_cross_sectional_peer_normalization,
    )

    recs = [
        {"symbol": f"00000{i}", "industry_name": "Tech", "signals": {"debt_to_assets_pct": "N/A" if i == 0 else 50.0, "net_income_ltm": 10.0}, "fragility_score": 30.0, "gate_action": "WATCH"}
        for i in range(6)
    ]
    out = apply_cross_sectional_peer_normalization(recs)
    assert len(out) == 6

    sc = build_scorecard(
        {"trend": {"delta_30d": None, "delta_90d": None}},
        50.0,
        {"sector_profile": "STANDARD", "subscores": {}, "point_scores": {}, "combo_score": 0.0, "combo_triggers": [], "missing_dimensions": [], "confidence": 0.8},
    )
    assert sc["delta_30d"] == 0.0 and sc["delta_90d"] == 0.0


def test_core_gate_and_expectations_guards() -> None:
    from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
    from equity_valuation_risk.core.expectations.engine import solve_implied_fcf_cagr
    from equity_valuation_risk.core.gate.rules import (
        evaluate_audit_restatement_regulatory,
        evaluate_cash_debt_paradox,
    )
    from equity_valuation_risk.core.ledger import (
        AccountingArchetype,
        FinancialPeriod,
        GovernanceSnapshot,
    )

    p = FinancialPeriod(
        report_period="2025-12-31",
        published_date="2026-03-31",
        known_at="2026-04-01T09:30:00+08:00",
        monetary_funds=80.0,
        cash_and_equivalents_end=0.0,  # omitted default
        total_assets=200.0,
        short_term_debt=60.0,
        interest_income=0.5,
    )
    res_cd = evaluate_cash_debt_paradox([p], AccountingArchetype.INDUSTRIAL)
    assert res_cd.metrics["non_cash_equivalent_gap"] == 0.0

    gov = GovernanceSnapshot(regulatory_measures=("no investigation found",))
    res_reg = evaluate_audit_restatement_regulatory([p], gov)
    from equity_valuation_risk.core.gate.rules import GateAction
    assert res_reg.action != GateAction.VETO

    cagr, note = solve_implied_fcf_cagr(float("nan"), 100.0, 0.10)
    assert cagr is None and note is not None
    prob, _ = BaseRateTable().feasibility_probability(float("nan"))
    assert prob == 0.0


def test_financial_fetcher_non_dec31_annual_ltm() -> None:
    from equity_valuation_risk.forensics.adapters.financial_fetcher import _compute_ltm

    ltm = _compute_ltm(
        [
            {"date": "2023-09-30", "revenue": 383.0},
            {"date": "2024-09-28", "revenue": 391.0},
        ],
        "revenue",
    )
    assert ltm == 391.0


# ---------------------------------------------------------------------------
# 4. Providers, PIT Engine & Valuation Adapters
# ---------------------------------------------------------------------------
def test_tushare_pagination_and_float_update_flag() -> None:
    from equity_valuation_risk.providers.tushare_provider import (
        TushareProvider,
        _pick_pit_revision,
    )

    sel, _ = _pick_pit_revision(
        [{"end_date": "2025-12-31", "ann_date": "2026-03-30", "update_flag": 1.0}],
        "2026-04-01",
    )
    assert "2025-12-31" in sel

    calls: list[dict] = []

    def fake_post(_url: str, body: dict) -> dict:
        calls.append(body["params"])
        if len(calls) == 1:
            return {"code": 0, "data": {"fields": ["ts_code"], "items": [["000001.SZ"]], "has_more": True}}
        return {"code": 0, "data": {"fields": ["ts_code"], "items": [["000002.SZ"]], "has_more": False}}

    tp = TushareProvider(token="dummy", post_json_fn=fake_post)
    rows = tp.query_table("stock_basic", {})
    assert len(rows) == 2
    assert calls[1]["offset"] == 1


def test_v3_guardrails_reject_nan_inf_bool() -> None:
    from equity_valuation_risk.core.gate.v3_guardrails import evaluate_v3_dual_guardrail

    res = evaluate_v3_dual_guardrail(
        "煤炭开采",
        pe_ttm=float("nan"),
        pb=True,  # type: ignore[arg-type]
        prev_roe_ann_pct=float("inf"),
        prev_ocfps=False,  # type: ignore[arg-type]
        require_cyclical_present=True,
    )
    assert res.passed is False
    assert res.cyclical_pass is False
    assert res.stability_pass is False


def test_data_builder_zero_preserved_and_inf_filtered() -> None:
    from equity_valuation_risk.valuation.adapters.data_builder import (
        _normalize_fs_row,
        _percentile_stats,
    )

    row = _normalize_fs_row(
        {
            "date": "2025-12-31",
            "q": {
                "ps": {"npatoshopc": {"t": 0.0}, "np": {"t": 500.0}},
                "bs": {"teatoshopc": {"t": 0.0}, "te": {"t": 2000.0}},
            },
        },
        "lixinger",
    )
    assert row["net_income"] == 0.0
    assert row["book_value"] == 0.0

    stats = _percentile_stats([10.0] * 10 + [float("inf")])
    assert stats is not None
    assert stats["current"] is None and stats["percentile"] is None


# ---------------------------------------------------------------------------
# 5. Risk Monitor & Earnings
# ---------------------------------------------------------------------------
def test_risk_monitor_suppressed_escape_and_event_pair_matching(tmp_path: Path) -> None:
    from equity_valuation_risk.risk_monitor.data.event_ingestor import (
        EventIngestor,
        NormalizedEvent,
    )
    from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvalResult
    from equity_valuation_risk.risk_monitor.engine.state_store import (
        AlertState,
        AlertStateStore,
    )

    store = AlertStateStore(tmp_path / "rm.db")
    ev = RuleEvalResult(
        rule_id="R1",
        security_id="600519.SH",
        as_of_date="2026-01-01",
        risk_dimensions=["fundamental"],
        rule_type="threshold",
        status="ok",
        triggered=True,
        severity="medium",
        confidence=float("nan"),
        thesis="t",
        trigger_logic="l",
    )
    store.apply_evaluation(ev, now=datetime(2026, 1, 1, tzinfo=UTC))
    store.conn.execute(
        "UPDATE alert_states SET state='SUPPRESSED', suppress_until='2020-01-01T00:00:00+00:00' WHERE security_id='600519.SH'"
    )
    store.conn.commit()
    # Expired suppress_until + escalation should escape SUPPRESSED
    ev_crit = RuleEvalResult(
        rule_id="R1",
        security_id="600519.SH",
        as_of_date="2026-01-02",
        risk_dimensions=["fundamental"],
        rule_type="threshold",
        status="ok",
        triggered=True,
        severity="critical",
        confidence=0.9,
        thesis="t",
        trigger_logic="l",
    )
    tr = store.apply_evaluation(ev_crit, trigger_action="escalate", now=datetime(2026, 1, 2, tzinfo=UTC))
    assert tr.new_state == AlertState.ESCALATED.value
    assert tr.should_notify is True

    # Strict JSON (no bare NaN in DB)
    raw_json = store.conn.execute("SELECT payload_json FROM alert_states").fetchone()[0]
    assert "NaN" not in raw_json

    # Sustain check rejects backward dates & resets after >14d gap
    assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-01-01", True) == 1
    assert store.record_sustain_check("600519.SH", "R1", "c1", "2025-12-01", True) == 1
    assert store.record_sustain_check("600519.SH", "R1", "c1", "2026-06-01", True) == 1

    # EventIngestor matches exact (source, event_type) pairs
    ing = EventIngestor(tmp_path / "ev.db")
    sched = ing.match_rules_for_events(
        [
            {"id": "R_DIV", "event_triggers": [{"source": "cninfo", "event_type": "dividend"}]},
            {"id": "R_FRAUD", "event_triggers": [{"source": "cninfo", "event_type": "regulatory_penalty"}]},
        ],
        [NormalizedEvent(security_id="600519.SH", source="cninfo", event_type="dividend", title="div", event_date="2026-01-01")],
        rule_sources=["cninfo"],
    )
    assert [r["id"] for r, _, _ in sched["600519.SH"]] == ["R_DIV"]


def test_earnings_forensics_adapter_blocks_nan() -> None:
    from equity_valuation_risk.earnings.domain.forensics_adapter import ForensicsAdapter
    from equity_valuation_risk.earnings.domain.models import (
        EarningsEventSnapshot,
        GateAction,
    )

    ev = EarningsEventSnapshot(
        stock_code="600519.SH",
        stock_name="Test",
        report_period="2025Q4",
        notice_datetime=datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
        t0_trade_date=date(2026, 1, 16),
        forecast_np_mid=float("nan"),
        forecast_deducted_np_mid=float("nan"),
        forecast_np_yoy=0.5,
    )
    res = ForensicsAdapter().evaluate(ev)
    action = res[0].action if isinstance(res, tuple) else res.action
    assert action == GateAction.HARD_VETO


# ---------------------------------------------------------------------------
# 6. Deep Research (FQE, Market Forensics, QoE Bridge, Portfolio Overlay)
# ---------------------------------------------------------------------------
def test_fqe_negative_capex_sign_and_sbc_cap_order() -> None:
    from equity_valuation_risk.deep_research.fqe import _compute_red_flags, _load_rules

    rules = _load_rules(None)
    rfs = _compute_red_flags(
        {"periods": [
            {
                "period": "2023-12-31",
                "period_type": "FY",
                "revenue": 900.0,
                "net_income": 90.0,
                "operating_cash_flow": 90.0,
                "capex": -70.0,
                "equity": 450.0,
                "total_assets": 750.0,
            },
            {
                "period": "2024-12-31",
                "period_type": "FY",
                "revenue": 1000.0,
                "net_income": 100.0,
                "operating_cash_flow": 100.0,
                "capex": -80.0,  # negative cash outflow convention -> FCF = 20, FCF/NI = 0.20
                "equity": 500.0,
                "total_assets": 800.0,
            }
        ]},
        rules,
    )
    rf_ids = {r.rule_id for r in rfs}
    assert "fq_cash_005" in rf_ids


def test_market_forensics_cash_pool_strict_and_hk_zero_adv() -> None:
    from equity_valuation_risk.deep_research.market_forensics import (
        _is_cash_debt_flag,
        evaluate_market_and_offbs_forensics,
    )

    # Critical fraud flag mentioning 短债 in description must NOT be whitelisted
    fraud = {
        "rule_id": "custom_fraud",
        "severity": "critical",
        "action": "VETO",
        "title": "重大造假疑云",
        "description": "涉及短债违约风险",
    }
    assert _is_cash_debt_flag(fraud) is False

    # HK halted/zero-ADV stock triggers hk_003
    res_hk = evaluate_market_and_offbs_forensics(
        {"symbol": "00001.HK", "market": "HK", "market_data": {"adv_20d": 0.0}, "periods": []},
    )
    assert any(f["rule_id"] == "hk_003" for f in res_hk["flags"])


def test_qoe_bridge_annual_and_portfolio_overlay_min_bucket() -> None:
    from equity_valuation_risk.deep_research.portfolio_overlay import (
        construct_decorrelated_portfolio,
    )
    from equity_valuation_risk.deep_research.qoe_bridge import _is_annual_period

    assert _is_annual_period(SimpleNamespace(period_type="annual", report_period="2024-12-31")) is True

    ov = construct_decorrelated_portfolio(
        [
            {"ticker": "A", "name": "A", "industry": "Tech", "macro_buckets": ["B1"], "conviction": 80, "fqe": 80, "moat": 80, "upside": 0.3},
            {"ticker": "B", "name": "B", "industry": "Med", "macro_buckets": ["B2"], "conviction": 75, "fqe": 75, "moat": 75, "upside": 0.25},
        ],
        target_n=3,
        max_bucket_share=0.25,
    )
    assert len(ov["selected"]) == 2


# ---------------------------------------------------------------------------
# Round 3 regression tests: cross-module contracts, PIT, risk & core invariants
# ---------------------------------------------------------------------------
def test_round3_framework_primitives() -> None:
    from equity_valuation_risk.common.numerics import (
        ensure_utc,
        finite_int,
        is_cn_st_name,
        norm_ymd,
    )

    assert finite_int(True) is None
    assert finite_int(float("nan")) is None
    assert finite_int("3") == 3
    assert is_cn_st_name("EAST MONEY") is False
    assert is_cn_st_name("BEST INC") is False
    assert is_cn_st_name("*ST康美") is True
    assert is_cn_st_name("ST中安") is True
    assert is_cn_st_name("乐视退") is True
    assert norm_ymd("2024-06-01") == "20240601"
    assert norm_ymd("20240506") == "20240506"
    assert norm_ymd("2024-06-01") > norm_ymd("20240506")
    assert ensure_utc(datetime(2026, 1, 1)).tzinfo is not None


def test_round3_kill_switch_fqe_f_and_vacuous_veto() -> None:
    from equity_valuation_risk.deep_research.kill_switch import (
        _extract_forensics_gate,
        _extract_fqe_verdict,
    )

    fqe_f = _extract_fqe_verdict({"grade": "F"}, cash_pool_whitelisted=False)
    assert fqe_f["action"] == "VETO"

    # VETO with empty veto_reasons must NOT be vacuously downgraded to PASS
    fg = _extract_forensics_gate(
        {
            "gate_action": "VETO",
            "combo_triggers": ["cash_debt_paradox_combo"],
            "veto_reasons": [],
            "is_blacklisted": False,
        },
        cash_pool_whitelisted=True,
    )
    assert fg["action"] == "VETO"


def test_round3_market_forensics_to_bool_and_red_team_nan() -> None:
    from equity_valuation_risk.deep_research.market_forensics import _to_bool
    from equity_valuation_risk.deep_research.red_team import adjudicate_red_team

    assert _to_bool(float("nan")) is False
    assert _to_bool(float("inf")) is False
    assert _to_bool(1.0) is True

    adj = adjudicate_red_team(
        {
            "market_bear_thesis": "bear thesis",
            "pre_mortem_scenarios": [
                {
                    "scenario_id": "S1",
                    "severity": "critical",
                    "causal_chain": ["step1"],
                    "estimated_downside_pct": float("nan"),
                }
            ],
            "kill_criteria": ["k1"],
            "rebuttals": [],
        }
    )
    assert adj["buy_allowed"] is False


def test_round3_core_gate_empty_pit_and_normalizer_roic() -> None:
    from equity_valuation_risk.core.gate.engine import evaluate_gate
    from equity_valuation_risk.core.ledger import (
        CanonicalFinancialLedger,
        FinancialPeriod,
    )
    from equity_valuation_risk.core.normalizer.engine import normalize_ledger
    from equity_valuation_risk.core.verdict import GateAction

    empty_ledger = CanonicalFinancialLedger(
        instrument_id="CN:600000.SH",
        symbol="600000.SH",
        name="TestCo",
        as_of="",
        periods=[],
    )
    q_gate, _ = evaluate_gate(empty_ledger, decision_at=None)
    assert q_gate.action == GateAction.WATCH

    neg_ic_ledger = CanonicalFinancialLedger(
        instrument_id="CN:600001.SH",
        symbol="600001.SH",
        name="CashCow",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-01",
                known_at="2025-04-01",
                revenue=1000.0,
                operating_profit=300.0,
                net_profit_parent=240.0,
                ocf=260.0,
                capex=20.0,
                cash_and_equivalents_end=900.0,
                short_term_debt=10.0,
                long_term_debt=0.0,
                parent_equity=-50.0,
                goodwill=0.0,
            )
        ],
    )
    norm = normalize_ledger(neg_ic_ledger, decision_at="2025-05-01")
    assert abs(norm.clean_invested_capital - (-40.0)) < 1e-6
    assert norm.clean_roic is None
    assert norm.clean_roic_status == "negative_or_near_zero_invested_capital"


def test_round3_cyclical_forward_cliff_reads_market_data() -> None:
    from equity_valuation_risk.core.ledger import (
        CanonicalFinancialLedger,
        MarketSnapshot,
    )
    from equity_valuation_risk.valuation.core.cyclical_normalizer import (
        evaluate_forward_cliff,
    )

    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600002.SH",
        symbol="600002.SH",
        name="CycCo",
        as_of="2026-01-01",
        market_data=MarketSnapshot(
            as_of="2026-01-01",
            price=10.0,
            market_cap=1000.0,
            shares_outstanding=100.0,
            guidance_next_fy_rev_growth=-0.25,
        ),
    )
    cliff = evaluate_forward_cliff(ledger)
    assert cliff["any_cliff_detected"] is True
    assert cliff["terminal_multiple_haircut_pct"] > 0.0


def test_round3_state_store_naive_now_escalate_and_st_regex(tmp_path: Path) -> None:
    from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvalResult
    from equity_valuation_risk.risk_monitor.engine.security_normalizer import (
        normalize_security,
    )
    from equity_valuation_risk.risk_monitor.engine.state_store import (
        AlertState,
        AlertStateStore,
    )

    assert normalize_security("300059.SZ", name="EAST MONEY").is_st is False
    assert normalize_security("600518.SH", name="*ST康美").is_st is True

    store = AlertStateStore(tmp_path / "rm3.db")
    ev_high = RuleEvalResult(
        rule_id="R1",
        security_id="600519.SH",
        as_of_date="2026-01-01",
        risk_dimensions=["governance"],
        rule_type="gate",
        status="triggered",
        triggered=True,
        severity="high",
        confidence=0.9,
        thesis="high alert",
        trigger_logic="l",
    )
    # Naive datetime must not raise TypeError
    store.apply_evaluation(ev_high, now=datetime(2026, 1, 1, 12, 0))
    ev_low = RuleEvalResult(
        rule_id="R1",
        security_id="600519.SH",
        as_of_date="2026-01-02",
        risk_dimensions=["governance"],
        rule_type="gate",
        status="triggered",
        triggered=True,
        severity="low",
        confidence=0.9,
        thesis="escalate event",
        trigger_logic="l",
    )
    tr = store.apply_evaluation(
        ev_low,
        trigger_action="escalate",
        now=datetime(2026, 1, 2, 12, 0),
    )
    assert tr.new_state == AlertState.ESCALATED.value
    # Escalating from high must bump to critical, never downgrade to medium
    assert tr.severity == "critical"


# ---------------------------------------------------------------------------
# Round 4 regression tests: convergence pass invariants
# ---------------------------------------------------------------------------
def test_round4_parse_portfolio_rejects_nan_and_bool() -> None:
    import pytest

    from equity_valuation_risk.risk_monitor.orchestrator.runner import parse_portfolio

    with pytest.raises(ValueError):
        parse_portfolio('{"600519.SH": {"weight": true, "notional_cny": 100}}')

    with pytest.raises(ValueError):
        parse_portfolio('[{"security_id": "600519.SH", "weight": "nan", "notional_cny": 100}]')


def test_round4_batch_runner_finite() -> None:
    from equity_valuation_risk.valuation.reporting.batch_runner import _extract_upside

    assert _extract_upside({"upside": float("nan"), "upside_diluted": 0.25}) == 0.25
    assert _extract_upside({"upside": True, "upside_diluted": 0.0}) == 0.0


def test_round5_fqe_bool_and_nan_rejection():
    """fqe._is_fin_num must reject bool, NaN, and Inf while accepting finite numbers."""
    from equity_valuation_risk.deep_research.fqe import _is_fin_num

    assert _is_fin_num(0) is True
    assert _is_fin_num(12.5) is True
    assert _is_fin_num(True) is False
    assert _is_fin_num(False) is False
    assert _is_fin_num(float("nan")) is False
    assert _is_fin_num(float("inf")) is False
    assert _is_fin_num(float("-inf")) is False


def test_round5_valuation_snapshot_preserves_zero_target_price(tmp_path: Path):
    """valuation/reporting/snapshot.py must preserve target_price_diluted=0.0 instead of falling back via `or`."""
    from equity_valuation_risk.valuation.reporting.snapshot import _extract_metrics

    case_dir = tmp_path / "2026-12-23"
    case_dir.mkdir(parents=True)
    summary = {
        "market_outputs": {
            "current_price": 10.0,
            "target_price_diluted": 0.0,
            "target_price_basic": 15.0,
            "upside_diluted": -1.0,
        },
        "dcf": {"wacc": 0.1, "terminal_growth": 0.02},
        "qc_status": "PASS",
    }
    (case_dir / "valuation_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    snap = _extract_metrics(case_dir)
    assert snap is not None
    assert snap["target_price"] == 0.0


def test_round6_safe_float_and_safe_int_reject_null_bool_nan():
    """safe_float/safe_int must never crash on None/NaN/Inf/bad strings and must reject bool."""
    from equity_valuation_risk.common.numerics import safe_float, safe_int

    assert safe_float(None, 0.25) == 0.25
    assert safe_float(True, 0.25) == 0.25
    assert safe_float(float("nan"), 0.25) == 0.25
    assert safe_float(float("inf"), 0.25) == 0.25
    assert safe_float("bad", 0.25) == 0.25
    assert safe_float(0.0, 0.25) == 0.0
    assert safe_float("1.5", 0.25) == 1.5

    assert safe_int(None, 5) == 5
    assert safe_int(False, 5) == 5
    assert safe_int(float("nan"), 5) == 5
    assert safe_int(0, 5) == 0
    assert safe_int("3.0", 5) == 3


def test_round7_forensics_gate_nan_confidence_triggers_watch():
    """NaN confidence in forensics gate must trigger WATCH, never silently PASS."""
    from equity_valuation_risk.forensics.engine.gate import build_forensics_gate

    res = build_forensics_gate(
        payload={"as_of_date": "2026-12-23", "signals": {}},
        score=0.0,
        details={
            "point_scores": {},
            "combo_triggers": [],
            "sector_profile": "STANDARD",
            "subscores": {},
            "missing_dimensions": [],
            "confidence": float("nan"),
        },
    )
    assert res["gate_action"] == "WATCH"


def test_round7_sqlite_stores_support_context_manager_and_busy_timeout(tmp_path: Path):
    """AlertStateStore and TTLCache must set busy_timeout and support context manager close."""
    from equity_valuation_risk.risk_monitor.data.cache import TTLCache
    from equity_valuation_risk.risk_monitor.engine.state_store import AlertStateStore

    with AlertStateStore(tmp_path / "alerts.db") as store:
        timeout_ms = store.conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout_ms >= 5000

    with TTLCache(tmp_path / "cache.db") as cache:
        timeout_ms = cache.conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout_ms >= 5000


def test_round5_framework_architecture_invariants():
    """CI architecture guard: enforce zero systemic anti-patterns across all src/equity_valuation_risk/*.py."""
    import ast
    import re

    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    assert src_root.is_dir()

    bare_except_hits: list[str] = []
    naive_now_hits: list[str] = []
    st_substr_hits: list[str] = []
    raw_json_write_hits: list[str] = []
    raw_json_dump_hits: list[str] = []
    open_no_encoding_hits: list[str] = []
    unguarded_isinstance_hits: list[str] = []
    unsafe_cast_dict_get_hits: list[str] = []
    unsafe_cast_or_chain_hits: list[str] = []
    http_no_timeout_hits: list[str] = []
    standalone_isnan_hits: list[str] = []
    sqlite_no_busy_timeout_hits: list[str] = []

    st_re = re.compile(r"""["']ST["']\s+in\s+[^\n]*\.upper\(\)""")

    tools_root = Path(__file__).resolve().parents[1] / "tools"
    scan_files = sorted(src_root.rglob("*.py")) + (sorted(tools_root.rglob("*.py")) if tools_root.is_dir() else [])
    repo_root = Path(__file__).resolve().parents[1]
    for py_file in scan_files:
        rel = str(py_file.relative_to(repo_root))
        if rel.endswith("common/numerics.py"):
            continue
        code = py_file.read_text(encoding="utf-8")
        lines = code.splitlines()
        tree = ast.parse(code, filename=rel)

        # Regex-based checks
        for idx_line, line in enumerate(lines, 1):
            if st_re.search(line):
                st_substr_hits.append(f"{rel}:{idx_line}")

        # AST-based checks
        for node in ast.walk(tree):
            # 1. Bare except:
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                bare_except_hits.append(f"{rel}:{node.lineno}")

            # 2. Naive datetime.now()
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "now"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "datetime"
                and not node.args
                and not node.keywords
            ):
                naive_now_hits.append(f"{rel}:{node.lineno}")

            # 3. Text-mode open() without encoding=
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "open"
            ):
                mode = "r"
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    mode = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        mode = kw.value.value
                has_enc = any(kw.arg == "encoding" for kw in node.keywords)
                if "b" not in mode and not has_enc:
                    open_no_encoding_hits.append(f"{rel}:{node.lineno}")

            # 4. isinstance(x, (int, float)) without bool check in surrounding window
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "isinstance"
                and len(node.args) == 2
                and isinstance(node.args[1], ast.Tuple)
            ):
                elts = {e.id for e in node.args[1].elts if isinstance(e, ast.Name)}
                if {"int", "float"}.issubset(elts):
                    lo = max(0, node.lineno - 4)
                    hi = min(len(lines), node.lineno + 5)
                    window = "\n".join(lines[lo:hi])
                    if "bool" not in window:
                        unguarded_isinstance_hits.append(f"{rel}:{node.lineno}")

            # 5. Any .write_text(...json.dumps(...)) (single-line or multi-line)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "write_text":
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "dumps"
                        and isinstance(sub.func.value, ast.Name)
                        and sub.func.value.id == "json"
                    ):
                        raw_json_write_hits.append(f"{rel}:{node.lineno}")
                        break

            # 6. Any raw json.dump(...) file write (must use atomic_write_json)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "dump"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "json"
            ):
                raw_json_dump_hits.append(f"{rel}:{node.lineno}")

            # 7. Any float/int(d.get(k, num_default)) (crashes if d[k] is None/NaN; must use safe_float/safe_int)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("float", "int")
                and len(node.args) == 1
            ):
                arg = node.args[0]
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Attribute)
                    and arg.func.attr == "get"
                    and len(arg.args) == 2
                    and isinstance(arg.args[1], ast.Constant)
                    and isinstance(arg.args[1].value, (int, float))
                    and not isinstance(arg.args[1].value, bool)
                ):
                    unsafe_cast_dict_get_hits.append(f"{rel}:{node.lineno}")

                # 8. Any float/int(expr or ...) (leaks NaN because bool(NaN) is True; must use safe_float/safe_int)
                if isinstance(arg, ast.BoolOp) and isinstance(arg.op, ast.Or):
                    unsafe_cast_or_chain_hits.append(f"{rel}:{node.lineno}")

            # 9. Any requests/session HTTP call without timeout=
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get", "post", "put", "delete", "request")
            ):
                val = node.func.value
                is_http = (
                    (isinstance(val, ast.Name) and val.id in ("requests", "session", "sess", "http"))
                    or (isinstance(val, ast.Attribute) and val.attr in ("session", "_session", "http", "_http"))
                )
                if is_http and not any(kw.arg == "timeout" for kw in node.keywords):
                    http_no_timeout_hits.append(f"{rel}:{node.lineno}")

            # 11. Standalone math.isnan / np.isnan in src/ without paired isinf or np.all(...) (leaks Inf; use isfinite/finite_float)
            if (
                rel.startswith("src/")
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "isnan"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("math", "np")
            ):
                line_src = lines[node.lineno - 1]
                if "isinf" not in line_src and "np.all(" not in line_src:
                    standalone_isnan_hits.append(f"{rel}:{node.lineno}")

            # 12. Every sqlite3.connect() in src/ must configure PRAGMA busy_timeout
            if (
                rel.startswith("src/")
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sqlite3"
            ):
                lo = max(0, node.lineno - 1)
                hi = min(len(lines), node.lineno + 10)
                if "busy_timeout" not in "\n".join(lines[lo:hi]):
                    sqlite_no_busy_timeout_hits.append(f"{rel}:{node.lineno}")

    assert not bare_except_hits, f"Bare except found: {bare_except_hits}"
    assert not naive_now_hits, f"Naive datetime.now() found: {naive_now_hits}"
    assert not st_substr_hits, f"Substring ST check found: {st_substr_hits}"
    assert not raw_json_write_hits, f"Raw .write_text(json.dumps(...)) found: {raw_json_write_hits}"
    assert not raw_json_dump_hits, f"Raw json.dump(...) found: {raw_json_dump_hits}"
    assert not open_no_encoding_hits, f"Text open() without encoding= found: {open_no_encoding_hits}"
    assert not unguarded_isinstance_hits, f"Unguarded isinstance(x, (int, float)) found: {unguarded_isinstance_hits}"
    assert not unsafe_cast_dict_get_hits, f"Unsafe float/int(d.get(k, num)) found: {unsafe_cast_dict_get_hits}"
    assert not unsafe_cast_or_chain_hits, f"Unsafe float/int(x or ...) found: {unsafe_cast_or_chain_hits}"
    assert not http_no_timeout_hits, f"HTTP call without timeout= found: {http_no_timeout_hits}"
    assert not standalone_isnan_hits, f"Standalone math/np.isnan without isinf found: {standalone_isnan_hits}"
    assert not sqlite_no_busy_timeout_hits, f"sqlite3.connect() without PRAGMA busy_timeout found: {sqlite_no_busy_timeout_hits}"


def test_round8_adversarial_nan_inf_fuzz_across_core_engines():
    """Adversarial fuzz guard: core engines must never crash or emit NaN/Inf on hostile inputs."""
    import math
    from dataclasses import asdict, is_dataclass

    from equity_valuation_risk.core.gate.engine import evaluate_gate
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
    from equity_valuation_risk.core.normalizer.engine import normalize_ledger
    from equity_valuation_risk.deep_research.fqe import evaluate_fqe
    from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
    from equity_valuation_risk.deep_research.market_forensics import evaluate_market_and_offbs_forensics
    from equity_valuation_risk.deep_research.portfolio_overlay import construct_decorrelated_portfolio
    from equity_valuation_risk.deep_research.qoe_bridge import build_automated_qoe_bridge
    from equity_valuation_risk.deep_research.seven_track_screener import SevenTrackCandidateInput, screen_seven_tracks
    from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
    from equity_valuation_risk.deep_research.variant_perception import evaluate_catalyst_clock
    from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
    from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score
    from equity_valuation_risk.valuation.core.cyclical_normalizer import (
        evaluate_forward_cliff,
        normalize_cyclical_earnings,
    )
    from equity_valuation_risk.valuation.core.engine import run_valuation
    from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route

    def _assert_all_finite(obj: object, label: str) -> None:
        if is_dataclass(obj) and not isinstance(obj, type):
            obj = asdict(obj)
        if isinstance(obj, float):
            assert math.isfinite(obj), f"{label} emitted non-finite float: {obj}"
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _assert_all_finite(v, f"{label}.{k}")
        elif isinstance(obj, (list, tuple)):
            for idx, v in enumerate(obj):
                _assert_all_finite(v, f"{label}[{idx}]")

    # Forensics
    fp = {
        "symbol": "000001.SZ",
        "signals": {
            "cash_to_assets_pct": float("nan"),
            "goodwill_to_equity_pct": float("inf"),
            "pledge_ratio_pct": True,
            "ar_days_yoy_delta": float("-inf"),
            "ocf_to_ni": None,
        },
    }
    _, f_score, f_details = compute_fragility_score(fp)
    _assert_all_finite(build_forensics_gate(fp, f_score, f_details), "forensics_gate")

    # Seven-track screener
    _assert_all_finite(
        screen_seven_tracks([
            SevenTrackCandidateInput(
                ticker="600519.SH", name="NanCo", industry="Tech",
                mv_yi=float("nan"), evr_gate="PASS", pe_ttm=float("inf"), pb=float("nan"),
            ),
            SevenTrackCandidateInput(
                ticker="000001.SZ", name="ZeroCo", industry="Tech",
                mv_yi=0.0, evr_gate="PASS", pe_ttm=0.0, pb=0.0,
            ),
        ]),
        "seven_track",
    )

    # FQE, Kill Switch, Portfolio Overlay, Variant Perception, Snapshot Diff
    _assert_all_finite(
        evaluate_fqe({
            "company": "HostileCo",
            "periods": [
                {"period": "2023", "revenue": float("nan"), "net_income": float("inf"), "ocf": True, "capex": float("-inf")},
                {"period": "2024", "revenue": 0.0, "net_income": 0.0, "ocf": 0.0, "capex": 0.0},
            ],
            "adjustments": [{"amount": float("nan")}, {"amount": "N/A"}, {"amount": True}],
        }),
        "fqe",
    )
    _assert_all_finite(
        aggregate_kill_switch(
            evr_gate="PASS",
            forensics_gate={"gate_action": "PASS", "fragility_score": float("nan")},
            fqe_verdict={"grade": "B", "scores": {"overall": float("nan")}},
        ),
        "kill_switch",
    )
    _assert_all_finite(
        construct_decorrelated_portfolio(
            candidates=[
                {"ticker": "A", "industry": "Tech", "expected_upside_pct": float("nan")},
                {"ticker": "B", "industry": "Tech", "expected_upside_pct": 0.35},
            ],
            returns_matrix={"A": [0.01, float("nan"), 0.01], "B": [0.02, 0.02, 0.02]},
        ),
        "portfolio_overlay",
    )
    _assert_all_finite(
        evaluate_catalyst_clock({"as_of_date": "2026-12-23", "catalysts": [{"title": "C", "months_to_catalyst": float("nan")}]}),
        "variant_perception",
    )
    _assert_all_finite(
        compute_snapshot_diff(
            prev_records=[{"ticker": "600519", "market": "CN", "evr_gate": "PASS", "upside_pct": float("nan")}],
            curr_records=[{"ticker": "600519", "market": "CN", "evr_gate": "WATCH", "upside_pct": float("inf")}],
        ),
        "snapshot_diff",
    )

    # Core ledger pipeline (latest period poisoned with NaN/Inf)
    led = CanonicalFinancialLedger(
        instrument_id="600000.SH", symbol="600000.SH", name="LatestNaNCo", as_of="2026-12-23",
        periods=[
            FinancialPeriod(report_period="2023-12-31", published_date="2024-04-01", known_at="2024-04-01", revenue=100.0, operating_profit=10.0, net_profit_parent=8.0, ocf=12.0, capex=2.0, da=3.0),
            FinancialPeriod(report_period="2024-12-31", published_date="2025-04-01", known_at="2025-04-01", revenue=float("nan"), operating_profit=float("inf"), net_profit_parent=float("-inf"), ocf=float("nan"), capex=float("nan"), da=float("nan")),
        ],
    )
    _assert_all_finite(normalize_ledger(led, decision_at="2026-12-23"), "normalizer")
    _assert_all_finite(evaluate_gate(led, decision_at="2026-12-23"), "core_gate")
    _assert_all_finite(normalize_cyclical_earnings(led, decision_at="2026-12-23"), "cyclical_norm")
    _assert_all_finite(evaluate_forward_cliff(led, decision_at="2026-12-23"), "forward_cliff")
    _assert_all_finite(resolve_valuation_route(led), "model_router")
    _assert_all_finite(build_automated_qoe_bridge(led, decision_at="2026-12-23"), "qoe_bridge")
    _assert_all_finite(evaluate_market_and_offbs_forensics(led, decision_at="2026-12-23"), "market_forensics")

    # Valuation engine
    v_summary, _ = run_valuation({
        "meta": {"company": "NaNCo", "symbol": "000002", "currency": "CNY", "valuation_date": "2026-12-23"},
        "market": {"current_price": float("nan"), "shares_basic": 100.0, "shares_diluted": 100.0},
        "financials": {"revenue": float("nan"), "ebit": float("inf"), "net_income": float("-inf"), "da": float("nan"), "capex": 0.0},
        "balance_sheet": {"cash": float("nan"), "debt": float("inf")},
        "assumptions": {"wacc": float("nan"), "terminal_growth": float("nan"), "tax_rate": float("nan"), "projection_years": 5},
    })
    _assert_all_finite(v_summary, "valuation_engine")


def test_round9_financial_fetcher_corrupted_cache_recovers(tmp_path: Path, monkeypatch):
    """Corrupted/truncated disk cache JSON must not crash ForensicsFinancialFetcher; it should fall back to fetch."""
    from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher

    bad_cache = tmp_path / "600519.json"
    bad_cache.write_text("{truncated_json", encoding="utf-8")

    fetcher = ForensicsFinancialFetcher(cache_dir=tmp_path)
    monkeypatch.setattr(
        fetcher,
        "_fetch_lixinger_statements",
        lambda code: {"name": "Kweichow Moutai", "industry_name": "Baijiu", "fs_rows": [{"date": "2024-12-31"}]},
    )
    bundle = fetcher.fetch_bundle("600519.SH", use_cache=True)
    assert bundle["from_cache"] is False
    assert bundle["name"] == "Kweichow Moutai"


def test_round9_quarterly_drift_and_dividend_quality_hostile_nan_inf():
    """quarterly_drift and dividend_quality must not crash or emit NaN/Inf on hostile inputs."""
    import math
    from dataclasses import asdict, is_dataclass

    from equity_valuation_risk.core.capital_allocation.dividend_quality import (
        AnnualCapitalFlowPoint,
        evaluate_dividend_quality,
    )
    from equity_valuation_risk.deep_research.quarterly_drift import QuarterlyPoint, detect_quarterly_drift

    def _assert_finite(obj: object, label: str) -> None:
        if is_dataclass(obj) and not isinstance(obj, type):
            obj = asdict(obj)
        if isinstance(obj, float):
            assert math.isfinite(obj), f"{label} emitted non-finite float: {obj}"
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _assert_finite(v, f"{label}.{k}")
        elif isinstance(obj, (list, tuple)):
            for idx, v in enumerate(obj):
                _assert_finite(v, f"{label}[{idx}]")

    q_res = detect_quarterly_drift([
        QuarterlyPoint(period_end="2024-03-31", revenue=100.0, gross_profit=30.0, net_income=8.0, gross_margin=0.30),
        QuarterlyPoint(period_end="2024-06-30", revenue=0.0, gross_profit=0.0, net_income=0.0, gross_margin=0.0),
        QuarterlyPoint(period_end="2025-03-31", revenue=float("nan"), gross_profit=float("inf"), net_income=float("-inf"), gross_margin=float("nan")),
    ])
    _assert_finite(q_res, "quarterly_drift")

    d_res = evaluate_dividend_quality([
        AnnualCapitalFlowPoint(fiscal_year=2022, operating_cash_flow=float("nan"), capex=1.0, cash_dividends_paid=10.0, net_profit_parent=20.0, total_debt=float("nan"), short_term_debt=0.0, cash_and_equivalents=5.0, shares_outstanding=100.0),
        AnnualCapitalFlowPoint(fiscal_year=2023, operating_cash_flow=float("inf"), capex=float("nan"), cash_dividends_paid=float("nan"), net_profit_parent=float("-inf"), total_debt=10.0, short_term_debt=float("inf"), cash_and_equivalents=float("nan"), shares_outstanding=0.0),
        AnnualCapitalFlowPoint(fiscal_year=2024, operating_cash_flow=0.0, capex=0.0, cash_dividends_paid=0.0, net_profit_parent=0.0, total_debt=0.0, short_term_debt=0.0, cash_and_equivalents=0.0, shares_outstanding=0.0),
    ])
    _assert_finite(d_res, "dividend_quality")


def test_round10_peer_norm_robust_zscore_nan_safe():
    """_robust_zscore must return 0.0 on NaN value and filter NaN/Inf from peer distribution."""
    from equity_valuation_risk.forensics.engine.peer_norm import _robust_zscore

    assert _robust_zscore(float("nan"), [1.0, 2.0, 3.0, 4.0]) == 0.0
    z = _robust_zscore(10.0, [1.0, 2.0, float("nan"), 3.0, float("inf"), 4.0])
    assert z > 0.0 and z <= 3.0


def test_round11_earnings_scorer_and_peer_norm_hostile_nan_inf():
    """ExpectationGapScorer and peer_norm must never emit NaN/Inf on hostile inputs."""
    import math
    from datetime import date, datetime

    from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
    from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
    from equity_valuation_risk.forensics.engine.peer_norm import evaluate_peer_percentile_flags

    # Engine 17: ExpectationGapScorer with NaN/Inf in valuation_percentile, revision_up_diffusion, consensus_np
    events = [
        EarningsEventSnapshot(
            stock_code="600001.SH",
            stock_name="AlphaCo",
            notice_datetime=datetime(2026, 4, 15, 18, 0),
            t0_trade_date=date(2026, 4, 16),
            report_period="2026Q1",
            forecast_np_mid=5000.0,
            forecast_np_yoy=0.50,
            forecast_deducted_np_mid=4800.0,
            consensus_np=3000.0,
            valuation_percentile=float("nan"),
            revision_up_diffusion=float("inf"),
            t0_close_return=float("nan"),
            t0_vol_ratio_20d=float("inf"),
        ),
        EarningsEventSnapshot(
            stock_code="600002.SH",
            stock_name="BetaCo",
            notice_datetime=datetime(2026, 4, 15, 18, 0),
            t0_trade_date=date(2026, 4, 16),
            report_period="2026Q1",
            forecast_np_mid=8000.0,
            forecast_np_yoy=0.60,
            forecast_deducted_np_mid=7600.0,
            consensus_np=4000.0,
            valuation_percentile=0.35,
            revision_up_diffusion=0.70,
        ),
        EarningsEventSnapshot(
            stock_code="600003.SH",
            stock_name="GammaCo",
            notice_datetime=datetime(2026, 4, 15, 18, 0),
            t0_trade_date=date(2026, 4, 16),
            report_period="2026Q1",
            forecast_np_mid=12000.0,
            forecast_np_yoy=0.75,
            forecast_deducted_np_mid=11500.0,
            consensus_np=5000.0,
            valuation_percentile=0.25,
            revision_up_diffusion=0.80,
        ),
    ]
    for mode in ("fundamental", "full"):
        scorer = ExpectationGapScorer(mode=mode)
        out = scorer.evaluate_all(events)
        assert len(out.passed) == 3
        for cand in out.passed:
            assert math.isfinite(cand.final_score)
            assert math.isfinite(cand.gap_magnitude_raw)
            assert math.isfinite(cand.under_traded_raw)
            for v in cand.details.values():
                if isinstance(v, float):
                    assert math.isfinite(v)

    # Engine 18: evaluate_peer_percentile_flags rejects Inf in subject and peer distribution
    flags = evaluate_peer_percentile_flags(
        subject_metrics={"ar_days": float("inf"), "ocf_to_ni": float("-inf"), "goodwill_pct": 0.6},
        peer_distributions={
            "ar_days": [10.0, 12.0, 15.0, float("inf")],
            "ocf_to_ni": [0.8, 0.9, 1.0, float("nan")],
            "goodwill_pct": [0.05, 0.06, 0.07, 0.08, float("inf")],
        },
        peer_group="TestGroup",
    )
    for fl in flags:
        assert math.isfinite(fl["value"])
        assert math.isfinite(fl["percentile"])
        assert math.isfinite(fl["robust_zscore"])
        assert math.isfinite(fl["peer_median"])


def test_round11_event_store_busy_timeout_and_cache_strict_json(tmp_path: Path):
    """ResearchEventStore must set PRAGMA busy_timeout and TTLCache must sanitize NaN to null."""
    from equity_valuation_risk.research.event_store import ResearchEventStore
    from equity_valuation_risk.risk_monitor.data.cache import TTLCache

    store = ResearchEventStore(tmp_path / "research")
    with store._connect() as conn:
        timeout_ms = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout_ms >= 5000

    with TTLCache(tmp_path / "rm_cache.db") as cache:
        cache.set("k1", {"val": float("nan"), "inf": float("inf"), "ok": 1.5}, ttl_seconds=60)
        got = cache.get("k1")
        assert got == {"val": None, "inf": None, "ok": 1.5}


def test_rule13_no_print_json_dumps_without_allow_nan_false() -> None:
    """CI AST Guard Rule 13: ban print(json.dumps(...)) without allow_nan=False across src/."""
    import ast

    violations: list[str] = []
    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not (isinstance(node.func, ast.Name) and node.func.id == "print"):
                continue
            for arg in node.args:
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Attribute)
                    and arg.func.attr == "dumps"
                    and isinstance(arg.func.value, ast.Name)
                    and arg.func.value.id == "json"
                ):
                    has_allow_nan_false = any(
                        kw.arg == "allow_nan"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is False
                        for kw in arg.keywords
                    )
                    if not has_allow_nan_false:
                        rel = py_file.relative_to(src_root.parent)
                        violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Rule 13 violations (use strict_json_dumps or allow_nan=False): {violations}"


def test_rounds_12_to_14_feature_value_rate_limiter_expectations_and_monitoring(tmp_path: Path) -> None:
    """Verify Rounds 12-14 invariants: FeatureValue, RateLimiter, Expectations NaN/Inf, Monitoring."""
    import math
    import pytest

    from equity_valuation_risk.core.expectations.engine import (
        compute_transparent_wacc,
        forward_dcf_enterprise_value,
    )
    from equity_valuation_risk.providers.cache import RateLimiter as ProviderRateLimiter
    from equity_valuation_risk.research.monitoring import ThesisIndicator, ThesisRecord, save_thesis_ledger
    from equity_valuation_risk.risk_monitor.data.cache import RateLimiter as RMRateLimiter
    from equity_valuation_risk.risk_monitor.engine.registry import FeatureValue

    # FeatureValue.__post_init__ coerces NaN/Inf floats to None + quality="missing"
    fv_nan = FeatureValue(value=float("nan"), source="test")
    assert fv_nan.value is None and fv_nan.quality == "missing"
    fv_inf = FeatureValue(value=float("-inf"), source="test")
    assert fv_inf.value is None and fv_inf.quality == "missing"
    fv_ok = FeatureValue(value=1.25, source="test")
    assert fv_ok.value == 1.25 and fv_ok.quality == "ok"

    # RateLimiter guards against NaN/Inf calls_per_second
    rl1 = ProviderRateLimiter(float("nan"))
    assert math.isfinite(rl1.min_interval) and rl1.min_interval > 0.0
    rl2 = RMRateLimiter(float("inf"))
    assert math.isfinite(rl2.min_interval) and rl2.min_interval > 0.0

    # Expectations WACC & DCF guard against NaN/Inf
    wacc, _ = compute_transparent_wacc(float("nan"), float("inf"), float("inf"), float("inf"))
    assert math.isfinite(wacc) and 0.06 <= wacc <= 0.14
    with pytest.raises(ValueError):
        forward_dcf_enterprise_value(100.0, 0.05, float("nan"), 5, 0.02)

    # ThesisIndicator.from_dict rejects NaN/Inf thresholds
    with pytest.raises(ValueError):
        ThesisIndicator.from_dict({
            "indicator_id": "ind1",
            "metric": "gross_margin",
            "period_basis": "annual",
            "operator": "gte",
            "threshold": float("nan"),
        })

    # save_thesis_ledger writes cleanly via atomic_write_json
    rec = ThesisRecord(
        thesis_id="th-1",
        instrument_id="CN:600519",
        claim="Test thesis",
        owner="analyst",
        expires_at="2027-12-25",
    )
    out_p = save_thesis_ledger(tmp_path, rec)
    assert out_p.exists()


def test_synthesized_evr_hardening_and_empirical_regressions() -> None:
    import pytest

    from equity_valuation_risk.core.expectations.engine import evaluate_expectations
    from equity_valuation_risk.core.forecast import ScenarioForecastInput
    from equity_valuation_risk.core.ledger import (
        AccountingArchetype,
        CanonicalFinancialLedger,
        FinancialPeriod,
        MarketSnapshot,
    )
    from equity_valuation_risk.core.verdict import GateAction, GateResult, NormalizedFinancials
    from equity_valuation_risk.deep_research.seven_track_screener import (
        SevenTrackCandidateInput,
        SevenTrackConfig,
        _eval_track_f,
    )
    from equity_valuation_risk.providers.market_snapshot import _SNAPSHOT_CACHE_VERSION
    from equity_valuation_risk.providers.tushare_provider import _effective_control_stakes

    # 1. ScenarioForecastInput rejects bool and NaN
    valid_kwargs: dict = {
        "scenario": "base",
        "base_year": 2025,
        "segments": (),
        "opex_ratio_by_year": {2026: 0.5},
        "tax_rate": 0.25,
        "da_ratio_of_revenue": 0.05,
        "total_capex_by_year": {2026: 1.0},
        "nwc_ratio_of_revenue": 0.1,
        "base_nwc": 0.0,
        "base_net_debt": 0.0,
        "diluted_shares": 100.0,
        "wacc": 0.09,
        "terminal_growth": 0.02,
    }
    ScenarioForecastInput(**valid_kwargs)
    with pytest.raises(ValueError):
        ScenarioForecastInput(**{**valid_kwargs, "da_ratio_of_revenue": float("nan")})
    with pytest.raises(ValueError):
        ScenarioForecastInput(**{**valid_kwargs, "base_net_debt": True})

    # 2. _effective_control_stakes filters nominees and merges exact-ratio same-group entries
    stakes = _effective_control_stakes([
        ("香港中央结算有限公司", 18.0, "境外法人"),
        ("中远海运集团有限公司", 20.0, "国有法人"),
        ("中远海运控股子公司", 20.0, "国有法人"),
        ("中国证券金融股份有限公司", 3.0, "国有法人"),
    ])
    assert stakes[0][1] == pytest.approx(40.0)
    assert stakes[1][0] == "中国证券金融股份有限公司"

    # 3. clean_roic <= 0 blocks GROWTH_PRICED_IN even with expanding FY earnings
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000001",
        symbol="000001.SZ",
        name="测试股",
        as_of="2026-12-25",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-01",
                known_at="2025-04-01",
                revenue=1000.0,
                operating_profit=120.0,
                net_profit_parent=100.0,
                ocf=110.0,
                period_type="FY",
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                revenue=1500.0,
                operating_profit=200.0,
                net_profit_parent=160.0,
                ocf=170.0,
                period_type="FY",
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-25",
            price=20.0,
            shares_outstanding=100.0,
            market_cap=2000.0,
            pe_ttm=10.0,
            pb=1.1,
            risk_free_rate_10y=0.025,
        ),
    )
    norm_neg_roic = NormalizedFinancials(
        clean_unrestricted_cash=100.0,
        clean_debt=0.0,
        clean_net_debt=0.0,
        clean_tangible_equity=800.0,
        clean_nopat=50.0,
        clean_fcf=40.0,
        clean_invested_capital=1000.0,
        clean_roic=-0.02,
        maintenance_capex=10.0,
        adjustments=[],
        archetype_supported=True,
    )
    gate_pass = GateResult(
        action=GateAction.PASS,
        max_weight_cap=0.10,
        fragility_score=10.0,
        band="LOW",
        veto_reasons=[],
        warnings=[],
        triggered_rules=[],
        combo_triggers=[],
    )
    ev = evaluate_expectations(ledger, norm_neg_roic, gate_pass, decision_at="2026-12-25")
    assert ev.regime_label == "VALUE_TRAP"

    # 4. Track F rejects profitable company with negative ocf_to_ni
    cfg = SevenTrackConfig()
    f_bad_ocf = SevenTrackCandidateInput(
        ticker="688002.SH",
        name="负现金流盈利科技",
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
        pe_ttm=30.0,
        ocf_to_ni=-0.5,
    )
    assert _eval_track_f(f_bad_ocf, cfg) is None

    # 5. Snapshot cache version bumped to 5
    assert _SNAPSHOT_CACHE_VERSION == 5


# ======================================================================

# Round 16: Canonical Period Framework, Cross-Period Isolation & Strict JSON Guards
# ======================================================================



def test_round16_ast_no_json_dumps_without_allow_nan_false() -> None:
    """Every json.dumps() call in src/equity_valuation_risk/ must specify allow_nan=False."""
    import ast

    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "dumps"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "json"
                ):
                    kw_map = {kw.arg: kw.value for kw in node.keywords}
                    an = kw_map.get("allow_nan")
                    if not (isinstance(an, ast.Constant) and an.value is False):
                        violations.append(f"{py_file.relative_to(src_root)}:{node.lineno}")
    assert not violations, f"json.dumps() without allow_nan=False found: {violations}"


def test_round16_ast_no_bare_dec31_or_lexicographic_period_sort() -> None:
    """core/ and deep_research/ must use canonical period helpers instead of bare -12-31 or raw report_period sorts."""
    import re

    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    rx_dec31 = re.compile(r'endswith\(["\']-12-31["\']\)')
    rx_lex_sort = re.compile(r'sort(?:ed)?\([^)]*(?:p\.report_period|get\("report_period"\)[^)]*\))')
    dec31_violations: list[str] = []
    sort_violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = str(py_file.relative_to(src_root))
        lines = py_file.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, 1):
            if rel.startswith(("core/", "deep_research/", "research/")) and rx_dec31.search(line):
                dec31_violations.append(f"{rel}:{lineno}: {line.strip()}")
            if (
                rx_lex_sort.search(line)
                and "period_sort_key" not in line
                and "normalize_period_end" not in line
                and "_infer_period_end_and_basis" not in line
            ):
                sort_violations.append(f"{rel}:{lineno}: {line.strip()}")
    assert not dec31_violations, f"Bare endswith('-12-31') found: {dec31_violations}"
    assert not sort_violations, f"Raw lexicographic report_period sort found: {sort_violations}"


def test_round16_pit_periods_chronological_sort_tushare_tags() -> None:
    """CanonicalFinancialLedger.pit_periods() must sort YYYYQ1 < YYYYH1 < YYYYQ3 < YYYYFY chronologically."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod

    shuffled = [
        FinancialPeriod(report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30"),
        FinancialPeriod(report_period="2025Q3", published_date="2025-10-28", known_at="2025-10-28"),
        FinancialPeriod(report_period="2025Q1", published_date="2025-04-28", known_at="2025-04-28"),
        FinancialPeriod(report_period="2025H1", published_date="2025-08-25", known_at="2025-08-25"),
        FinancialPeriod(report_period="2026Q1", published_date="2026-04-28", known_at="2026-04-28"),
    ]
    ledger = CanonicalFinancialLedger(
        instrument_id="600001.SH",
        symbol="600001.SH",
        name="SortCo",
        as_of="2026-12-25",
        periods=shuffled,
    )
    ordered = [p.report_period for p in ledger.pit_periods()]
    assert ordered == ["2025Q1", "2025H1", "2025Q3", "2025FY", "2026Q1"]
    assert [p.period_type for p in ledger.pit_periods()] == ["Q1", "H1", "Q3", "FY", "Q1"]


def test_round16_gate_no_cross_period_mixing_and_st_redline_on_fy_tags() -> None:
    """Gate rules must not mix YTD/FY periods and must detect consecutive FY losses on YYYYFY tags."""
    from equity_valuation_risk.core.gate.rules import (
        evaluate_balance_sheet_st_redline,
        evaluate_cash_debt_paradox,
        evaluate_profit_ocf_scissors,
    )
    from equity_valuation_risk.core.ledger import AccountingArchetype, FinancialPeriod, GovernanceSnapshot

    # 1. Profit-OCF scissors: healthy company with 2025FY + 2026Q1 must NOT trigger false 3M-vs-12M scissors
    fy24 = FinancialPeriod(
        report_period="2024FY", published_date="2025-03-30", known_at="2025-03-30",
        revenue=100e8, deducted_net_profit=10e8, ocf=11e8, accounts_receivable=10e8, inventory=10e8,
    )
    fy25 = FinancialPeriod(
        report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
        revenue=110e8, deducted_net_profit=11e8, ocf=12e8, accounts_receivable=11e8, inventory=11e8,
    )
    q1_26 = FinancialPeriod(
        report_period="2026Q1", published_date="2026-04-28", known_at="2026-04-28",
        revenue=28e8, deducted_net_profit=2.8e8, ocf=0.5e8, accounts_receivable=11.5e8, inventory=11.5e8,
    )
    scissors_res = evaluate_profit_ocf_scissors([fy24, fy25, q1_26], AccountingArchetype.INDUSTRIAL)
    assert scissors_res.triggered is False

    # 2. Balance-sheet ST redline: consecutive YYYYFY losses + severe equity erosion MUST trigger
    loss_24 = FinancialPeriod(
        report_period="2024FY", published_date="2025-04-28", known_at="2025-04-28",
        revenue=50e8, net_profit_parent=-8e8, ocf=-5e8, total_assets=100e8, total_liabilities=70e8, parent_equity=30e8,
    )
    loss_25 = FinancialPeriod(
        report_period="2025FY", published_date="2026-04-28", known_at="2026-04-28",
        revenue=25e8, net_profit_parent=-12e8, ocf=-6e8, total_assets=85e8, total_liabilities=70e8, parent_equity=15e8,
    )
    st_res = evaluate_balance_sheet_st_redline([loss_24, loss_25], GovernanceSnapshot(), AccountingArchetype.INDUSTRIAL)
    assert st_res.triggered is True
    assert st_res.metrics.get("consecutive_fy_loss") is True

    # 3. Cash-debt paradox: 2026Q3 uses 2025FY beginning-of-year cash rather than 2026H1
    p_fy25 = FinancialPeriod(
        report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
        monetary_funds=100e8, cash_and_equivalents_end=95e8, total_assets=200e8, interest_income=2.5e8,
    )
    p_h126 = FinancialPeriod(
        report_period="2026H1", published_date="2026-08-25", known_at="2026-08-25",
        monetary_funds=400e8, cash_and_equivalents_end=390e8, total_assets=500e8, interest_income=1.5e8,
    )
    p_q326 = FinancialPeriod(
        report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28",
        monetary_funds=100e8, cash_and_equivalents_end=95e8, total_assets=200e8,
        short_term_debt=60e8, interest_income=1.5e8,
    )
    cdp_res = evaluate_cash_debt_paradox([p_fy25, p_h126, p_q326], AccountingArchetype.INDUSTRIAL)
    # Using prior FY25 cash (100e8), avg cash = 100e8, annualized interest = 2.0e8 -> yield 2.0% (healthy, not paradox)
    assert cdp_res.triggered is False


def test_round16_normalizer_tushare_interim_yield_and_fallback() -> None:
    """Normalizer must recognize YYYYQ3 tags for interest annualization and YYYYFY fallback."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
    from equity_valuation_risk.core.normalizer.engine import normalize_ledger

    fy24 = FinancialPeriod(
        report_period="2024FY", published_date="2025-03-30", known_at="2025-03-30",
        monetary_funds=40e8, cash_and_equivalents_end=39e8, interest_income=1.6e8,
        short_term_debt=15e8, total_assets=150e8, parent_equity=80e8, revenue=100e8,
        operating_profit=15e8, net_profit_parent=12e8, ocf=14e8, capex=3e8,
    )
    fy25 = FinancialPeriod(
        report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
        monetary_funds=42e8, cash_and_equivalents_end=40e8, interest_income=1.7e8,
        short_term_debt=25e8, total_assets=160e8, parent_equity=90e8, revenue=110e8,
        operating_profit=17e8, net_profit_parent=14e8, ocf=16e8, capex=3e8,
    )
    q3_26 = FinancialPeriod(
        report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28",
        monetary_funds=38e8, cash_and_equivalents_end=35e8, interest_income=0.0,
        short_term_debt=24e8, total_assets=165e8, parent_equity=95e8, revenue=85e8,
        operating_profit=13e8, net_profit_parent=11e8, ocf=12e8, capex=2e8,
    )
    led = CanonicalFinancialLedger(
        instrument_id="300373.SZ", symbol="300373.SZ", name="TushareInterimCo",
        as_of="2026-12-25", periods=[fy24, fy25, q3_26],
    )
    res = normalize_ledger(led, decision_at="2026-12-25")
    assert any("interim_interest_income_omitted" in n and "2025FY" in n for n in res.notes)


def test_round16_bridge_no_cross_period_yoy_and_board_revenue_threshold() -> None:
    """Bridge must not compute 9M-vs-6M YoY for newly listed stocks and must enforce board-aware revenue floors."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
    from equity_valuation_risk.deep_research.bridge import (
        ledger_to_forensics_payload,
        ledger_to_fqe_facts,
        ledger_to_risk_monitor_features,
    )

    # Newly listed BSE stock (830001.BJ): 1 FY (2025FY) + 2 interims (2026H1, 2026Q3), revenue 0.8e8 (> 0.5e8 BSE floor)
    led_bse = CanonicalFinancialLedger(
        instrument_id="830001.BJ", symbol="830001.BJ", name="北交测试", as_of="2026-12-25",
        periods=[
            FinancialPeriod(
                report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
                revenue=0.8e8, net_profit_parent=0.1e8, ocf=0.12e8, total_assets=3e8, parent_equity=2e8,
                accounts_receivable=0.1e8, inventory=0.1e8,
            ),
            FinancialPeriod(
                report_period="2026H1", published_date="2026-08-25", known_at="2026-08-25",
                revenue=0.45e8, net_profit_parent=0.06e8, ocf=0.07e8, total_assets=3.2e8, parent_equity=2.1e8,
                accounts_receivable=0.12e8, inventory=0.11e8,
            ),
            FinancialPeriod(
                report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28",
                revenue=0.70e8, net_profit_parent=0.09e8, ocf=0.10e8, total_assets=3.4e8, parent_equity=2.2e8,
                accounts_receivable=0.13e8, inventory=0.12e8,
            ),
        ],
    )
    rm = ledger_to_risk_monitor_features(led_bse, decision_at="2026-12-25")
    assert rm["operating_revenue_below_threshold"].value is False
    assert "profit_growth_yoy" not in rm

    fp = ledger_to_forensics_payload(led_bse, decision_at="2026-12-25")
    assert fp["signals"].get("ar_growth_minus_rev_growth") is None
    assert fp["signals"].get("inv_growth_minus_rev_growth") is None

    # Full 2-FY + H1 + Q3 Tushare ledger: single-quarter decomposition must work on YYYYQ3 / YYYYH1
    led_full = CanonicalFinancialLedger(
        instrument_id="600519.SH", symbol="600519.SH", name="单季拆分测试", as_of="2026-12-25",
        periods=[
            FinancialPeriod(
                report_period="2024FY", published_date="2025-03-30", known_at="2025-03-30",
                revenue=100e8, net_profit_parent=20e8, ocf=22e8, total_assets=200e8, parent_equity=150e8,
            ),
            FinancialPeriod(
                report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
                revenue=110e8, net_profit_parent=22e8, ocf=24e8, total_assets=220e8, parent_equity=165e8,
            ),
            FinancialPeriod(
                report_period="2026H1", published_date="2026-08-25", known_at="2026-08-25",
                revenue=55e8, net_profit_parent=11e8, ocf=12e8, total_assets=230e8, parent_equity=170e8,
            ),
            FinancialPeriod(
                report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28",
                revenue=85e8, net_profit_parent=17e8, ocf=18e8, total_assets=240e8, parent_equity=175e8,
            ),
        ],
    )
    facts = ledger_to_fqe_facts(led_full, decision_at="2026-12-25")
    assert "latest_single_quarter" in facts
    assert facts["latest_single_quarter"]["period"] == "2026Q3"
    assert abs(facts["latest_single_quarter"]["revenue"] - 30e8) < 1e-2


def test_round16_market_forensics_and_quarterly_drift_tushare_tags() -> None:
    """market_forensics and quarterly_drift must recognize YYYYFY / YYYYQ3 Tushare period tags."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
    from equity_valuation_risk.deep_research.market_forensics import _select_annual_periods
    from equity_valuation_risk.deep_research.quarterly_drift import extract_quarterly_drift_from_ledger

    periods = [
        FinancialPeriod(report_period="2024FY", published_date="2025-03-30", known_at="2025-03-30", revenue=100e8, net_profit_parent=10e8, operating_profit=12e8),
        FinancialPeriod(report_period="2025Q3", published_date="2025-10-28", known_at="2025-10-28", revenue=80e8, net_profit_parent=8e8, operating_profit=9.6e8),
        FinancialPeriod(report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30", revenue=110e8, net_profit_parent=11e8, operating_profit=13.2e8),
        FinancialPeriod(report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28", revenue=90e8, net_profit_parent=9.6e8, operating_profit=11.5e8),
    ]
    annuals = _select_annual_periods(periods)
    assert [p.report_period for p in annuals] == ["2024FY", "2025FY"]

    led = CanonicalFinancialLedger(
        instrument_id="600001.SH", symbol="600001.SH", name="DriftTagCo",
        as_of="2026-12-25", periods=periods,
    )
    drift = extract_quarterly_drift_from_ledger(led, decision_at="2026-12-25")
    assert isinstance(drift, dict)
    assert "alerts" in drift


# ======================================================================

# Round 17: QoE Bridge, Case Inputs, Monitoring Cross-Period & Atomic Write Guards
# ======================================================================



def test_round17_qoe_bridge_no_cross_period_nwc_or_ytd_buyback_summing() -> None:
    """QoE bridge must not diff NWC across FY->H1->Q3 or sum overlapping YTD buybacks when <2 FY exist."""
    from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
    from equity_valuation_risk.deep_research.qoe_bridge import build_automated_qoe_bridge

    led = CanonicalFinancialLedger(
        instrument_id="600001.SH",
        symbol="600001.SH",
        name="NewIPO",
        as_of="2026-12-25",
        periods=[
            FinancialPeriod(
                report_period="2025FY", published_date="2026-03-30", known_at="2026-03-30",
                revenue=100e8, operating_profit=15e8, net_profit_parent=12e8, ocf=13e8,
                capex=2e8, da=2e8, accounts_receivable=10e8, inventory=10e8, accounts_payable=5e8,
                total_assets=120e8, parent_equity=60e8, share_repurchase_spend=5e8,
            ),
            FinancialPeriod(
                report_period="2026H1", published_date="2026-08-25", known_at="2026-08-25",
                revenue=50e8, operating_profit=7.5e8, net_profit_parent=6e8, ocf=6.5e8,
                capex=1e8, da=1e8, accounts_receivable=20e8, inventory=20e8, accounts_payable=5e8,
                total_assets=125e8, parent_equity=63e8, share_repurchase_spend=10e8,
            ),
            FinancialPeriod(
                report_period="2026Q3", published_date="2026-10-28", known_at="2026-10-28",
                revenue=75e8, operating_profit=11e8, net_profit_parent=9e8, ocf=9.5e8,
                capex=1.5e8, da=1.5e8, accounts_receivable=30e8, inventory=30e8, accounts_payable=5e8,
                total_assets=130e8, parent_equity=66e8, share_repurchase_spend=15e8,
            ),
        ],
    )
    res = build_automated_qoe_bridge(led, decision_at="2026-12-25")
    # Only 1 FY and 1 Q3 exist -> no comparable multi-year NWC window -> normalized_delta_nwc must be 0.0
    assert res.normalized_delta_nwc == 0.0
    # 3Y buybacks must use annual_periods (5e8), NOT 5+10+15=30e8 (>30% of equity)
    assert res.repurchase_adjusted_goodwill_mode is False


def test_round17_case_inputs_and_monitoring_tushare_tags_same_slot_yoy() -> None:
    """case_inputs and monitoring must resolve YYYYQ3/YYYYFY tags and compute same-slot YoY."""
    from equity_valuation_risk.research.case_inputs import build_locked_forecast_comparisons
    from equity_valuation_risk.research.monitoring import (
        ThesisIndicator,
        ThesisRecord,
        extract_observations_from_ledger,
    )

    ledger = {
        "periods": [
            {"report_period": "2025Q3", "known_at": "2025-10-28", "revenue": 80.0, "net_profit_parent": 8.0},
            {"report_period": "2025FY", "known_at": "2026-03-30", "revenue": 120.0, "net_profit_parent": 12.0},
            {"report_period": "2026Q3", "known_at": "2026-10-28", "revenue": 100.0, "net_profit_parent": 10.0},
        ]
    }
    # Spec uses ISO date 2026-09-30 while ledger uses 2026Q3 -> must match and compare vs 2025Q3 (+25%), NOT 2025FY (-16.7%)
    comps = build_locked_forecast_comparisons(
        [{"report_period": "2026-09-30", "metric": "revenue_yoy", "pre_guidance_forecast": 0.20}],
        ledger,
        decision_at="2026-12-25",
    )
    assert len(comps) == 1
    assert abs(comps[0].actual_value - 0.25) < 1e-6

    rec = ThesisRecord(
        thesis_id="t1",
        instrument_id="600001.SH",
        claim="Test",
        owner="analyst",
        expires_at="2027-12-31",
        indicators=[
            ThesisIndicator(
                indicator_id="rev_yoy",
                metric="revenue_yoy",
                operator=">=",
                threshold=0.10,
                period_basis="Q",
            )
        ],
    )
    obs = extract_observations_from_ledger(rec, ledger, as_of_date="2026-12-25")["rev_yoy"]
    q3_26 = [o for o in obs if o.period_end == "2026Q3"]
    assert len(q3_26) == 1
    assert q3_26[0].period_basis == "Q3"
    assert q3_26[0].value is not None and abs(q3_26[0].value - 0.25) < 1e-6


def test_rule14_no_unguarded_json_dumps_or_dump_across_src() -> None:
    """CI AST Guard Rule 14: ban ALL json.dumps/json.dump without allow_nan=False across src/."""
    src_root = Path("src/equity_valuation_risk")
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = str(py_file)
        if rel.endswith("common/numerics.py"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in ("dumps", "dump")
                and isinstance(func.value, ast.Name)
                and func.value.id == "json"
            ):
                allow_nan_kw = [kw for kw in node.keywords if kw.arg == "allow_nan"]
                is_false = (
                    len(allow_nan_kw) == 1
                    and isinstance(allow_nan_kw[0].value, ast.Constant)
                    and allow_nan_kw[0].value.value is False
                )
                if not is_false:
                    violations.append(f"{rel}:{node.lineno}")
    assert not violations, (
        f"Rule 14 violations (use strict_json_dumps or allow_nan=False): {violations}"
    )


def test_rule15_no_non_atomic_text_writes_across_src() -> None:
    """CI AST Guard Rule 15: ban .write_text() and text-mode open(..., 'w') outside common/numerics.py."""
    src_root = Path("src/equity_valuation_risk")
    violations: list[str] = []
    write_modes = {"w", "wt", "w+", "wt+", "w+t"}
    for py_file in sorted(src_root.rglob("*.py")):
        rel = str(py_file)
        if rel.endswith("common/numerics.py"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "write_text":
                violations.append(f"{rel}:{node.lineno} (.write_text)")
                continue
            # open(path, "w") or path.open("w")
            is_open_builtin = isinstance(func, ast.Name) and func.id == "open"
            is_open_method = isinstance(func, ast.Attribute) and func.attr == "open"
            if not (is_open_builtin or is_open_method):
                continue
            mode_val = None
            if is_open_builtin and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode_val = node.args[1].value
            elif is_open_method and len(node.args) >= 1 and isinstance(node.args[0], ast.Constant):
                mode_val = node.args[0].value
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                    mode_val = kw.value.value
            if isinstance(mode_val, str) and mode_val in write_modes:
                violations.append(f"{rel}:{node.lineno} (open mode={mode_val!r})")
    assert not violations, (
        f"Rule 15 violations (use atomic_write_text): {violations}"
    )


def test_rule16_no_nan_bypass_max_min_float_second_arg() -> None:
    """CI AST Guard Rule 16: ban max(var, float_const) / min(var, float_const) NaN-bypass patterns."""
    src_root = Path("src/equity_valuation_risk")
    violations: list[str] = []

    def _is_float_literal(n: ast.AST) -> bool:
        if isinstance(n, ast.Constant) and isinstance(n.value, float):
            return True
        if (
            isinstance(n, ast.UnaryOp)
            and isinstance(n.op, ast.USub)
            and isinstance(n.operand, ast.Constant)
            and isinstance(n.operand.value, float)
        ):
            return True
        return False

    for py_file in sorted(src_root.rglob("*.py")):
        rel = str(py_file)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not (isinstance(node.func, ast.Name) and node.func.id in ("max", "min")):
                continue
            if len(node.args) != 2 or node.keywords:
                continue
            a0, a1 = node.args
            if _is_float_literal(a1) and not _is_float_literal(a0):
                violations.append(f"{rel}:{node.lineno} ({node.func.id}(var, float))")
    assert not violations, (
        f"Rule 16 violations (put float literal first to prevent NaN bypass): {violations}"
    )


def test_round15_16_base_rates_and_charts_nan_inf_bool_hardening(tmp_path: Path) -> None:
    """Adversarial regression tests for BaseRateTable.from_dict and generate_sensitivity_heatmap."""
    import pytest

    from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
    from equity_valuation_risk.valuation.reporting.charts import generate_sensitivity_heatmap

    # 1. BaseRateTable.from_dict strictly rejects NaN/Inf/bool/malformed cdf_points and bad sample_size
    bad_payloads = [
        {"distributions": {"default": {"sample_size": 100, "cdf_points": [[float("nan"), 0.5], [0.1, 0.9]]}}},
        {"distributions": {"default": {"sample_size": 100, "cdf_points": [[0.05, float("inf")], [0.1, 0.9]]}}},
        {"distributions": {"default": {"sample_size": 100, "cdf_points": [[True, 0.5], [0.1, 0.9]]}}},
        {"distributions": {"default": {"sample_size": 100, "cdf_points": [[0.05, False], [0.1, 0.9]]}}},
        {"distributions": {"default": {"sample_size": 100, "cdf_points": [[0.05]]}}},
        {"distributions": {"default": {"sample_size": float("nan"), "cdf_points": [[0.05, 0.2], [0.2, 0.9]]}}},
        {"distributions": {"default": {"sample_size": True, "cdf_points": [[0.05, 0.2], [0.2, 0.9]]}}},
        {"distributions": {"default": {"sample_size": -10, "cdf_points": [[0.05, 0.2], [0.2, 0.9]]}}},
    ]
    for bad in bad_payloads:
        with pytest.raises(ValueError):
            BaseRateTable.from_dict(bad)

    valid_tbl = BaseRateTable.from_dict(
        {
            "default_key": "default",
            "distributions": {
                "default": {
                    "sector_key": "default",
                    "display_name": "Default",
                    "sample_size": 250,
                    "cdf_points": [[0.0, 0.2], [0.1, 0.7], [0.2, 0.95]],
                }
            },
        }
    )
    assert valid_tbl.distributions["default"].sample_size == 250

    # 2. generate_sensitivity_heatmap handles all-Inf / bool / NaN cells without crashing
    out_inf = tmp_path / "heatmap_all_inf.png"
    summary_inf = {
        "meta": {"company": "InfTest"},
        "market_outputs": {"current_price": 10.0},
        "sensitivity": {
            "wacc_vs_terminal_growth": {
                "wacc_axis": [0.08, 0.09],
                "terminal_growth_axis": [0.02, 0.03],
                "prices": [[float("inf"), float("-inf")], [float("nan"), True]],
            }
        },
    }
    assert generate_sensitivity_heatmap(summary_inf, out_inf) is None

    out_mix = tmp_path / "heatmap_mixed.png"
    summary_mix = {
        "meta": {"company": "MixTest"},
        "market_outputs": {"current_price": 10.0},
        "sensitivity": {
            "wacc_vs_terminal_growth": {
                "wacc_axis": [0.08, 0.09],
                "terminal_growth_axis": [0.02, 0.03],
                "prices": [[12.5, float("inf")], [float("nan"), 9.5]],
            }
        },
    }
    res_mix = generate_sensitivity_heatmap(summary_mix, out_mix)
    assert res_mix == out_mix and out_mix.exists()


def test_prefreeze_shanghai_tz_and_safe_parse_iso_date():
    """Verify Shanghai timezone helpers and defensive ISO date parsing."""
    from datetime import date, datetime
    from equity_valuation_risk.common.numerics import (
        SHANGHAI_TZ,
        safe_parse_iso_date,
        shanghai_today,
        shanghai_today_iso,
    )

    assert str(SHANGHAI_TZ) == "Asia/Shanghai"
    today_d = shanghai_today()
    assert isinstance(today_d, date)
    assert shanghai_today_iso() == today_d.isoformat()

    assert safe_parse_iso_date("2026-12-26") == date(2026, 12, 26)
    assert safe_parse_iso_date("2026-12-26T18:30:00+08:00") == date(2026, 12, 26)
    assert safe_parse_iso_date(datetime(2026, 1, 2, 12, 0)) == date(2026, 1, 2)
    assert safe_parse_iso_date(date(2026, 1, 2)) == date(2026, 1, 2)
    for bad in (None, True, False, "", "NaT", "none", "null", "not-a-date", "2026-13-45"):
        assert safe_parse_iso_date(bad) is None


def test_prefreeze_external_fromisoformat_guards():
    """Malformed external date/timestamp strings fail cleanly instead of crashing."""
    import pytest
    from equity_valuation_risk.earnings.storage.local_file_provider import parse_snapshot_record
    from equity_valuation_risk.exporters.fpe_restrictions import _to_tz_iso

    # fpe_restrictions._to_tz_iso falls back to UTC ISO string on malformed timestamp
    out = _to_tz_iso("not-a-valid-timestamp")
    assert out.endswith("Z") and len(out) == 20
    assert _to_tz_iso("2026-12-26") == "2026-12-26T15:00:00+08:00"
    assert _to_tz_iso("2026-12-26T09:00:00Z") == "2026-12-26T09:00:00+00:00"

    # local_file_provider raises explicit contextual ValueError on malformed dates
    with pytest.raises(ValueError, match="notice_datetime"):
        parse_snapshot_record({
            "stock_code": "600519.SH",
            "notice_datetime": "bad-dt",
            "forecast_np_mid": 100.0,
        })
    with pytest.raises(ValueError, match="t0_trade_date"):
        parse_snapshot_record({
            "stock_code": "600519.SH",
            "t0_trade_date": "bad-date",
            "forecast_np_mid": 100.0,
        })


def test_prefreeze_ast_guard_no_naive_date_today():
    """AST CI guard: forbid naive date.today() calls across src/equity_valuation_risk/."""
    import ast
    from pathlib import Path

    src_root = Path(__file__).resolve().parents[1] / "src" / "equity_valuation_risk"
    offenders: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "today"
                and not node.args
                and not node.keywords
            ):
                offenders.append(f"{py_file.relative_to(src_root)}:{node.lineno}")
    assert not offenders, f"Found naive date.today() calls: {offenders}"
