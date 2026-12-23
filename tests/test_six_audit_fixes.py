"""Regression tests for the 6 EVR cross-sectional screener & snapshot audit fixes.

1. market_snapshot: never hardcode evr_gate="PASS"; default to NOT_EVALUATED and block clean-gate tracks.
2. market_snapshot: require >=36 monthly samples for 5Y percentiles; do not fabricate 52W pos from monthly unadjusted closes.
3. market_snapshot: align all 4 financial statements to a unified end_date per stock (no cross-period splicing).
4. weekly_screener: baseline run (no prior snapshot) emits empty new_entrants/featured_new/dropped_out.
5. seven_track_screener + weekly_screener: deduplicate multi-track scores by orthogonal factor clusters and cap max_per_industry.
6. market_snapshot: label annualization_basis and flag seasonal industries for interim data.
"""

from __future__ import annotations

from pathlib import Path

from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
    SevenTrackConfig,
    compute_cluster_dedup_score,
    evaluate_evr_clean_base,
)
from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen
from equity_valuation_risk.providers.market_snapshot import (
    _annualization_basis,
    _index_pit_by_stock_end,
    _is_seasonal_industry,
    _percentile_rank,
    _pick_aligned_pit_period,
)


def test_fix1_not_evaluated_gate_blocks_clean_tracks():
    c = SevenTrackCandidateInput(
        ticker="600519.SH",
        name="Test",
        industry="白酒",
        evr_gate="NOT_EVALUATED",
        parent_equity=100.0,
        debt_ratio=0.2,
        ocf=20.0,
        net_income=15.0,
        pe_ttm=8.0,
        pb=1.1,
        dv_ttm_pct=5.0,
    )
    ok, reasons = evaluate_evr_clean_base(c, SevenTrackConfig())
    assert ok is False
    assert any("EVR_GATE_NOT_EVALUATED" in r for r in reasons)


def test_fix2_percentile_requires_min_samples():
    assert _percentile_rank(10.0, [8.0, 9.0, 11.0, 12.0]) is None  # default min=36
    assert _percentile_rank(10.0, [float(i) for i in range(1, 37)]) is not None


def test_fix3_four_statement_alignment_prevents_cross_period_splicing():
    cutoff = "20261222"
    # Stock has Q3 2026 in fi/inc/bs, missing in cf; H1 2026 is present in ALL 4 tables
    fi_idx = _index_pit_by_stock_end(
        [
            {"ts_code": "000001.SZ", "end_date": "20260930", "ann_date": "20261025", "update_flag": "0"},
            {"ts_code": "000001.SZ", "end_date": "20260630", "ann_date": "20260820", "update_flag": "0"},
        ],
        cutoff,
    )
    inc_idx = _index_pit_by_stock_end(
        [
            {"ts_code": "000001.SZ", "end_date": "20260930", "ann_date": "20261025", "update_flag": "0"},
            {"ts_code": "000001.SZ", "end_date": "20260630", "ann_date": "20260820", "update_flag": "0"},
        ],
        cutoff,
    )
    bs_idx = _index_pit_by_stock_end(
        [
            {"ts_code": "000001.SZ", "end_date": "20260930", "ann_date": "20261025", "update_flag": "0"},
            {"ts_code": "000001.SZ", "end_date": "20260630", "ann_date": "20260820", "update_flag": "0"},
        ],
        cutoff,
    )
    cf_idx = _index_pit_by_stock_end(
        [
            {"ts_code": "000001.SZ", "end_date": "20260630", "ann_date": "20260820", "update_flag": "0"},
        ],
        cutoff,
    )
    end_d, fi, inc, bs, cf, aligned = _pick_aligned_pit_period("000001.SZ", fi_idx, inc_idx, bs_idx, cf_idx)
    assert aligned is True
    assert end_d == "20260630"
    assert fi["_end"] == inc["_end"] == bs["_end"] == cf["_end"] == "20260630"


def test_fix4_and_fix5_baseline_run_cluster_dedup_and_industry_cap(tmp_path: Path):
    # Cluster dedup: hitting both CashCow & WCKing (same CASH_FLOW cluster) -> n_clusters == 1
    clusters, n_cl, cl_sc = compute_cluster_dedup_score(
        {"G_HIGH_OCF_YIELD": 80.0, "I_NEGATIVE_WC_MOAT": 60.0}
    )
    assert clusters == ["CASH_FLOW"]
    assert n_cl == 1
    assert cl_sc == 80.0

    # Hitting CashCow + DeepValue (two orthogonal clusters) -> n_clusters == 2
    clusters2, n_cl2, cl_sc2 = compute_cluster_dedup_score(
        {"G_HIGH_OCF_YIELD": 80.0, "A_DEEP_VALUE_DIVIDEND": 70.0}
    )
    assert sorted(clusters2) == ["CASH_FLOW", "VALUATION"]
    assert n_cl2 == 2
    assert cl_sc2 == 75.0

    # Week 1 baseline run emits NO new_entrants or featured_new
    cands = [
        SevenTrackCandidateInput(
            ticker=f"60020{i}.SH",
            name=f"铝企{i}",
            industry="铝",
            mv_yi=100.0,
            price=10.0,
            pe_ttm=8.0,
            pb=1.3,
            dv_ttm_pct=5.0,
            roic_pct=15.0,
            ocf=10.0,
            net_income=8.0,
            ocf_yield_pct=12.0,
            ocf_to_ni=1.25,
            parent_equity=60.0,
            debt_ratio=0.35,
            dedt_yoy_pct=20.0,
            rev_yoy_pct=15.0,
        )
        for i in range(4)
    ]
    res1 = run_weekly_screen(cands, out_dir=tmp_path, as_of="2026-12-15", max_per_industry=2, max_per_macro=5)
    assert res1["is_baseline_run"] is True
    assert res1["new_entrants_count"] == 0
    assert res1["featured_new"] == []

    # Week 2 adds 4 new aluminum stocks -> max_per_industry=2 caps featured_new at 2
    new_cands = cands + [
        SevenTrackCandidateInput(
            ticker=f"60030{i}.SH",
            name=f"新铝企{i}",
            industry="铝",
            mv_yi=110.0,
            price=11.0,
            pe_ttm=8.0,
            pb=1.3,
            dv_ttm_pct=5.0,
            roic_pct=15.0,
            ocf=10.0,
            net_income=8.0,
            ocf_yield_pct=12.0,
            ocf_to_ni=1.25,
            parent_equity=60.0,
            debt_ratio=0.35,
            dedt_yoy_pct=20.0,
            rev_yoy_pct=15.0,
        )
        for i in range(4)
    ]
    res2 = run_weekly_screen(new_cands, out_dir=tmp_path, as_of="2026-12-22", max_per_industry=2, max_per_macro=5)
    assert res2["is_baseline_run"] is False
    alu_feat = [r for r in res2["featured_new"] if r.get("industry") == "铝"]
    assert len(alu_feat) <= 2


def test_fix6_annualization_basis_and_seasonal_flag():
    assert _annualization_basis("20261231") == "FY_ACTUAL"
    assert _annualization_basis("20260930") == "SIMPLE_ANNUALIZED_Q3"
    assert _annualization_basis("20260630") == "SIMPLE_ANNUALIZED_H1"
    assert _annualization_basis("20260331") == "SIMPLE_ANNUALIZED_Q1"
    assert _is_seasonal_industry("船舶") is True
    assert _is_seasonal_industry("游戏") is True
    assert _is_seasonal_industry("煤炭开采") is True
    assert _is_seasonal_industry("家用电器") is False


def test_cross_sectional_forensic_pre_gate_rules():
    from equity_valuation_risk.providers.market_snapshot import (
        evaluate_cross_sectional_evr_gate,
    )

    # Clean aligned company -> PASS
    gate, flags = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=True,
        parent_equity=100.0,
        goodwill_to_equity=0.05,
        debt_ratio=0.40,
        cash=50.0,
        short_debt=20.0,
        ocf=18.0,
        net_income=15.0,
        ar_yoy_pct=10.0,
        rev_yoy_pct=12.0,
        ar_to_rev=0.10,
        pledge_ratio_pct=5.0,
    )
    assert gate == "PASS" and flags == []

    # High pledge (35%) -> WATCH
    gate_w, flags_w = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=True,
        parent_equity=100.0,
        goodwill_to_equity=0.05,
        debt_ratio=0.40,
        cash=50.0,
        short_debt=20.0,
        ocf=18.0,
        net_income=15.0,
        ar_yoy_pct=10.0,
        rev_yoy_pct=12.0,
        ar_to_rev=0.10,
        pledge_ratio_pct=35.0,
    )
    assert gate_w == "WATCH"
    assert any("HIGH_PLEDGE" in f for f in flags_w)

    # Extreme pledge (55%) -> VETO
    gate_v, flags_v = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=True,
        parent_equity=100.0,
        goodwill_to_equity=0.05,
        debt_ratio=0.40,
        cash=50.0,
        short_debt=20.0,
        ocf=18.0,
        net_income=15.0,
        ar_yoy_pct=10.0,
        rev_yoy_pct=12.0,
        ar_to_rev=0.10,
        pledge_ratio_pct=55.0,
    )
    assert gate_v == "VETO"
    assert any("EXTREME_PLEDGE" in f for f in flags_v)

    # Unaligned statements -> NOT_EVALUATED
    gate_ne, flags_ne = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=False,
        parent_equity=100.0,
        goodwill_to_equity=0.05,
        debt_ratio=0.40,
        cash=50.0,
        short_debt=20.0,
        ocf=18.0,
        net_income=15.0,
        ar_yoy_pct=10.0,
        rev_yoy_pct=12.0,
        ar_to_rev=0.10,
        pledge_ratio_pct=0.0,
    )
    assert gate_ne == "NOT_EVALUATED"

    # 3+ simultaneous WATCH flags -> escalate to VETO
    gate_esc, flags_esc = evaluate_cross_sectional_evr_gate(
        is_st=False,
        is_aligned=True,
        parent_equity=100.0,
        goodwill_to_equity=0.40,
        debt_ratio=0.75,
        cash=10.0,
        short_debt=40.0,
        ocf=-5.0,
        net_income=10.0,
        ar_yoy_pct=50.0,
        rev_yoy_pct=5.0,
        ar_to_rev=0.30,
        pledge_ratio_pct=35.0,
    )
    assert gate_esc == "VETO"
    assert "MULTI_FLAG_FORENSIC_ESCALATION" in flags_esc


def test_daily_52w_qfq_handles_stock_split(tmp_path: Path):
    from equity_valuation_risk.providers.market_snapshot import (
        _load_or_update_daily_52w_qfq,
    )

    class _FakeTP:
        def query_table(self, api_name, params, *, fields=None, ttl_seconds=0):
            td = params["trade_date"]
            if api_name == "daily":
                # 20260301 (pre-split, adj=1.0): high=24, low=16 -> qfq high=12, low=8
                # 20260901 (post-2for1-split, adj=2.0): high=11, low=9 -> qfq high=11, low=9
                if td == "20260301":
                    return [{"ts_code": "600519.SH", "high": 24.0, "low": 16.0, "close": 20.0}]
                if td == "20260901":
                    return [{"ts_code": "600519.SH", "high": 11.0, "low": 9.0, "close": 10.0}]
            if api_name == "adj_factor":
                if td == "20260301":
                    return [{"ts_code": "600519.SH", "adj_factor": 1.0}]
                if td == "20260901":
                    return [{"ts_code": "600519.SH", "adj_factor": 2.0}]
            return []

    warnings: list[str] = []
    stocks, days = _load_or_update_daily_52w_qfq(
        _FakeTP(),  # type: ignore[arg-type]
        as_of_iso="2026-12-22",
        open_days=["20260301", "20260901"],
        cache_path=tmp_path / "d52.json",
        warnings=warnings,
        max_workers=1,
    )
    assert days == 2
    assert stocks["600519.SH"]["high_52w"] == 12.0
    assert stocks["600519.SH"]["low_52w"] == 8.0
    assert stocks["600519.SH"]["days"] == 2


def test_framework_invariant_high_conviction_mos_requires_positive_mos_and_floors_extreme_neg():
    from equity_valuation_risk.core.expectations.engine import evaluate_expectations
    from equity_valuation_risk.core.ledger import (
        AccountingArchetype,
        CanonicalFinancialLedger,
        FinancialPeriod,
        MarketSnapshot,
    )
    from equity_valuation_risk.core.verdict import (
        GateAction,
        GateResult,
        NormalizedFinancials,
    )

    # Case A: EPV < price (MOS < 0) even with high base_rate -> MUST NOT be HIGH_CONVICTION_MOS
    ledger = CanonicalFinancialLedger(
        instrument_id="000807.SZ",
        symbol="000807.SZ",
        name="云铝股份",
        as_of="2026-12-22",
        archetype=AccountingArchetype.CYCLICAL_COMMODITY,
        periods=[
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-03-20", known_at="2026-03-20",
                revenue=500.0,
                net_profit_parent=60.0,
                ocf=80.0,
                total_assets=400.0,
                total_liabilities=120.0,
                parent_equity=280.0,
            )
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-22",
            price=20.28,
            shares_outstanding=100.0,
            market_cap=2028.0,
            pe_ttm=20.0,
            pb=2.0,
            risk_free_rate_10y=0.022,
        ),
    )
    norm_neg_mos = NormalizedFinancials(
        clean_nopat=160.0,  # EPV ~ 160/0.087 / 100 = 18.39 < 20.28
        clean_fcf=220.0,    # high latest FCF -> negative implied CAGR -> base_rate >= 0.70
        clean_debt=0.0,
        clean_net_debt=0.0,
        clean_tangible_equity=1200.0,
        clean_unrestricted_cash=100.0,
        clean_invested_capital=1000.0,
        clean_roic=0.15,
        maintenance_capex=20.0,
        adjustments=[],
        archetype_supported=True,
    )
    gate_pass = GateResult(action=GateAction.PASS, max_weight_cap=1.0, fragility_score=0.0, band="LOW", veto_reasons=[], warnings=[], triggered_rules=[], combo_triggers=[])
    res_a = evaluate_expectations(ledger, norm_neg_mos, gate_pass)
    assert res_a.margin_of_safety_pct is not None and res_a.margin_of_safety_pct < 0.0
    assert res_a.regime_label != "HIGH_CONVICTION_MOS"

    # Case B: Thin post-debt EPV (asset_floor > EPV) -> MOS floored at -2.0 with audit notes
    norm_thin = NormalizedFinancials(
        clean_nopat=10.0,
        clean_fcf=10.0,
        clean_debt=50.0,
        clean_net_debt=10.0,  # EPV ~ (10/0.085 - 10)/100 = 1.07 vs price 20.28 (raw MOS ~ -18x)
        clean_tangible_equity=950.0,  # asset floor ~ 9.5/sh > EPV 1.07/sh
        clean_unrestricted_cash=100.0,
        clean_invested_capital=1000.0,
        clean_roic=0.15,
        maintenance_capex=20.0,
        adjustments=[],
        archetype_supported=True,
    )
    res_b = evaluate_expectations(ledger, norm_thin, gate_pass)
    assert res_b.margin_of_safety_pct == -2.0
    assert any("floored at -200.0%" in n for n in res_b.notes)
    assert any("Asset floor" in n and "exceeds EPV" in n for n in res_b.notes)


def test_framework_invariant_snapshot_cache_key_isolates_parameters(tmp_path: Path):
    from equity_valuation_risk.providers.market_snapshot import (
        build_ashare_market_snapshot,
    )

    class _FakeTP:
        is_available = True

        def query_table(self, api_name, params, *, fields=None, ttl_seconds=0):
            if api_name == "trade_cal":
                return [{"cal_date": "20261222"}]
            if api_name == "stock_basic":
                return [{"ts_code": "600519.SH", "name": "贵州茅台", "industry": "白酒", "list_date": "20010827"}]
            if api_name == "daily_basic":
                return [{"ts_code": "600519.SH", "close": 1500.0, "pe_ttm": 20.0, "pb": 7.0, "ps_ttm": 10.0, "dv_ttm": 3.5, "total_mv": 188000000.0}]
            if api_name == "pledge_stat":
                return [{"ts_code": "600519.SH", "end_date": "20261218", "pledge_ratio": 0.0}]
            if api_name == "fina_indicator_vip":
                return [{"ts_code": "600519.SH", "ann_date": "20261025", "end_date": "20260930", "update_flag": "0", "tr_yoy": 15.0, "dt_netprofit_yoy": 15.0, "grossprofit_margin": 91.0, "roic": 25.0, "debt_to_assets": 18.0}]
            if api_name == "income_vip":
                return [{"ts_code": "600519.SH", "ann_date": "20261025", "end_date": "20260930", "update_flag": "0", "revenue": 1200e8, "n_income_attr_p": 600e8}]
            if api_name == "balancesheet_vip":
                return [{"ts_code": "600519.SH", "ann_date": "20261025", "end_date": "20260930", "update_flag": "0", "money_cap": 1500e8, "total_hldr_eqy_exc_min_int": 2200e8, "total_assets": 2700e8, "total_liab": 500e8}]
            if api_name == "cashflow_vip":
                return [{"ts_code": "600519.SH", "ann_date": "20261025", "end_date": "20260930", "update_flag": "0", "n_cashflow_act": 650e8}]
            return []

    tp = _FakeTP()
    # First run with run_forensic_pre_gate=False -> NOT_EVALUATED
    c1, _ = build_ashare_market_snapshot(
        "2026-12-22", tushare_provider=tp, cache_dir=tmp_path, fetch_val_history=False, run_forensic_pre_gate=False  # type: ignore[arg-type]
    )
    assert c1[0].evr_gate == "NOT_EVALUATED"

    # Second run in SAME cache_dir with run_forensic_pre_gate=True -> MUST NOT return stale NOT_EVALUATED cache
    c2, _ = build_ashare_market_snapshot(
        "2026-12-22", tushare_provider=tp, cache_dir=tmp_path, fetch_val_history=False, run_forensic_pre_gate=True  # type: ignore[arg-type]
    )
    assert c2[0].evr_gate == "PASS"


def test_framework_invariant_manifest_records_financial_quality_module(tmp_path: Path):
    from equity_valuation_risk.core.ledger import (
        AccountingArchetype,
        CanonicalFinancialLedger,
        FinancialPeriod,
        MarketSnapshot,
    )
    from equity_valuation_risk.deep_research.bridge import run_research_workbench
    from equity_valuation_risk.deep_research.case import load_manifest

    ledger = CanonicalFinancialLedger(
        instrument_id="600519.SH",
        symbol="600519.SH",
        name="贵州茅台",
        as_of="2026-12-22",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2024-12-31", published_date="2025-03-30", known_at="2025-03-30",
                revenue=1500e8, net_profit_parent=750e8, ocf=800e8,
                total_assets=2500e8, total_liabilities=450e8, parent_equity=2050e8,
            ),
            FinancialPeriod(
                report_period="2025-12-31", published_date="2026-03-30", known_at="2026-03-30",
                revenue=1700e8, net_profit_parent=850e8, ocf=900e8,
                total_assets=2800e8, total_liabilities=500e8, parent_equity=2300e8,
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2026-12-22", price=1500.0, shares_outstanding=12.56e8,
            market_cap=18840e8, pe_ttm=22.0, pb=8.0, risk_free_rate_10y=0.022,
        ),
    )
    run_research_workbench(
        ticker="600519.SH",
        as_of_date="2026-12-22",
        case_dir=tmp_path / "case",
        ledger=ledger,
        run_evr_core=False,
        run_risk_monitor=False,
        run_forensics=False,
        run_fqe_engine=True,
        run_qa_audit=False,
    )
    mf = load_manifest(tmp_path / "case")
    fq_mod = (mf.get("modules") or {}).get("financial_quality")
    assert fq_mod is not None
    assert fq_mod["status"] == "completed"
    assert fq_mod["summary"]["grade"] in {"A", "B", "C", "D"}
    assert fq_mod["summary"]["overall_score"] is not None
