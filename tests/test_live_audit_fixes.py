"""Regression tests for live 5,459-stock A-share audit fixes (P0-P3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.normalizer import normalize_ledger
from equity_valuation_risk.deep_research.fqe import _compute_accrual_quality
from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
    classify_price_position,
)
from equity_valuation_risk.deep_research.weekly_screener import (
    render_weekly_research_pack_markdown,
    run_weekly_screen,
)
from equity_valuation_risk.providers.market_snapshot import (
    _single_quarter_dedt,
    build_ashare_market_snapshot,
)
from equity_valuation_risk.providers.tushare_provider import TushareProvider


def test_single_quarter_dedt_derivation_from_ytd() -> None:
    fi_by_se = {
        ("600001.SH", "20260331"): {"profit_dedt": 100.0},
        ("600001.SH", "20260630"): {"profit_dedt": 260.0},
        ("600001.SH", "20260930"): {"profit_dedt": 450.0},
        ("600001.SH", "20261231"): {"q_dtprofit": 210.0, "profit_dedt": 700.0},
    }
    assert _single_quarter_dedt(fi_by_se, "600001.SH", "20260331") == pytest.approx(100.0)
    assert _single_quarter_dedt(fi_by_se, "600001.SH", "20260630") == pytest.approx(160.0)
    assert _single_quarter_dedt(fi_by_se, "600001.SH", "20260930") == pytest.approx(190.0)
    assert _single_quarter_dedt(fi_by_se, "600001.SH", "20261231") == pytest.approx(210.0)


def test_market_snapshot_fixes_metadata_real_estate_ttm_ocf_pledge_and_winsor(
    tmp_path: Path,
) -> None:
    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        params = payload.get("params") or {}
        if api == "trade_cal":
            return {
                "code": 0,
                "data": {"fields": ["cal_date"], "items": [["20261224"], ["20261225"]]},
            }
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [
                        ["600519.SH", "贵州茅台", "白酒", "20010827"],
                        ["000036.SZ", "华联控股", "全国地产", "19940617"],
                    ],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [
                        ["600519.SH", 1500.0, 20.0, 6.0, 10.0, 3.5, 1.8e8],
                        ["000036.SZ", 4.0, 12.0, 0.8, 1.0, 1.0, 6e5],
                    ],
                },
            }
        if api == "pledge_stat":
            if params.get("end_date") == "20261225":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "end_date", "pledge_ratio"],
                        "items": [["600519.SH", "20261225", 55.0]],
                    },
                }
            return {"code": 0, "data": {"fields": ["ts_code", "end_date", "pledge_ratio"], "items": []}}
        if api == "fina_indicator_vip":
            period = params.get("period")
            items = []
            if period == "20260930":
                items = [["600519.SH", "20261025", "20260930", "1", 600e8, 800.0, 12.0, 91.0, 25.0, 28.0, 20.0, 40.0, None, None, None]]
            elif period == "20260630":
                items = [["600519.SH", "20260820", "20260630", "1", 390e8, 10.0, 10.0, 91.0, 16.0, 18.0, 20.0, 25.0, None, None, None]]
            elif period == "20250930":
                items = [["600519.SH", "20251025", "20250930", "1", 520e8, 11.0, 11.0, 91.0, 24.0, 27.0, 20.0, 35.0, None, None, None]]
            elif period == "20250630":
                items = [["600519.SH", "20250820", "20250630", "1", 350e8, 10.0, 10.0, 91.0, 16.0, 18.0, 20.0, 24.0, None, None, None]]
            return {
                "code": 0,
                "data": {
                    "fields": [
                        "ts_code", "ann_date", "end_date", "update_flag", "profit_dedt",
                        "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "roe",
                        "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy", "q_netprofit_yoy",
                    ],
                    "items": items,
                },
            }
        if api == "income_vip":
            period = params.get("period")
            items = []
            if period == "20260930":
                items = [["600519.SH", "20261025", "20261025", "20260930", "1", 1200e8, 1200e8, 600e8, 2e8, 1e8, 10e8]]
            elif period == "20251231":
                items = [["600519.SH", "20260401", "20260401", "20251231", "1", 1600e8, 1600e8, 800e8, 3e8, 1e8, 12e8]]
            elif period == "20250930":
                items = [["600519.SH", "20251025", "20251025", "20250930", "1", 1100e8, 1100e8, 550e8, 2e8, 1e8, 9e8]]
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp", "int_exp", "int_inc"],
                    "items": items,
                },
            }
        if api == "balancesheet_vip":
            period = params.get("period")
            items = []
            if period in ("20260930", "20251231", "20250930"):
                items = [["600519.SH", "20261025", "20261025", period, "1", 500e8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1e8, 1e8, 500e8, 100e8, 0.0, 0.0, 2500e8, 3000e8, 500e8]]
            return {
                "code": 0,
                "data": {
                    "fields": [
                        "ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap",
                        "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable",
                        "accounts_receiv", "oth_receiv", "inventories", "contract_liab", "adv_receipts", "goodwill",
                        "total_hldr_eqy_exc_min_int", "total_assets", "total_liab",
                    ],
                    "items": items,
                },
            }
        if api == "cashflow_vip":
            period = params.get("period")
            items = []
            if period == "20260930":
                # Seasonal weak Q3 YTD OCF (50e8 vs 600e8 NI), but TTM OCF = 50 + 950 - 100 = 900e8 vs TTM NI = 850e8
                items = [["600519.SH", "20261025", "20261025", "20260930", "1", 50e8]]
            elif period == "20251231":
                items = [["600519.SH", "20260401", "20260401", "20251231", "1", 950e8]]
            elif period == "20250930":
                items = [["600519.SH", "20251025", "20251025", "20250930", "1", 100e8]]
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "n_cashflow_act"],
                    "items": items,
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    cands, meta = build_ashare_market_snapshot(
        "2026-12-25",
        tushare_provider=tp,
        cache_dir=tmp_path,
        fetch_val_history=False,
        fetch_daily_52w=False,
        fetch_pledge_stat=True,
    )
    assert meta["excluded_real_estate_count"] == 1
    assert meta["pledge_stat_covered"] == 1
    assert [c.ticker for c in cands] == ["600519.SH"]
    c = cands[0]
    # 2026Q3 single-quarter = 600-390 = 210, 2025Q3 = 520-350 = 170 -> +23.53%
    assert c.q_dedt_yoy_pct == pytest.approx((210.0 - 170.0) / 170.0 * 100.0, rel=1e-4)
    # TTM OCF/NI = 900 / 850 ≈ 1.0588 (not seasonal 50 / 600 = 0.0833)
    assert c.ocf_to_ni == pytest.approx(900.0 / 850.0, rel=1e-4)
    # Winsorization capped dt_netprofit_yoy=800 -> 500
    assert c.dedt_yoy_pct == 500.0
    # Metadata populated
    assert c.annualization_basis == "TTM"
    assert c.is_seasonal_industry is False
    assert c.val_history_note == "val_history_disabled"
    assert c.price_52w_source == "daily_52w_disabled"
    # Batch pledge_stat 55% flows into forensics engine and elevates fragility_score
    cands_no_pledge, meta_no_pledge = build_ashare_market_snapshot(
        "2026-12-25",
        tushare_provider=tp,
        cache_dir=None,
        fetch_val_history=False,
        fetch_daily_52w=False,
        fetch_pledge_stat=False,
    )
    assert meta_no_pledge["pledge_stat_covered"] == 0
    assert c.evr_fragility_score is not None
    assert cands_no_pledge[0].evr_fragility_score is not None
    assert c.evr_fragility_score > cands_no_pledge[0].evr_fragility_score


def test_tushare_fetch_ledger_preserves_industry() -> None:
    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {"fields": ["ts_code", "name", "industry"], "items": [["600519.SH", "贵州茅台", "白酒"]]},
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    ledger = tp.fetch_ledger("600519.SH", "2026-12-25")
    assert ledger["industry"] == "白酒"


def test_fqe_accrual_quality_matches_lower_is_better_spec() -> None:
    def _score_for(accrual: float) -> float:
        # avg_assets = 100, ni - ocf = accrual * 100
        periods = [
            {"net_income": 10.0, "operating_cash_flow": 10.0, "total_assets": 100.0},
            {"net_income": 10.0, "operating_cash_flow": 10.0 - accrual * 100.0, "total_assets": 100.0},
        ]
        return _compute_accrual_quality(periods)

    assert _score_for(-0.02) == 1.0
    assert _score_for(0.0) == pytest.approx(0.8)
    assert _score_for(0.03) == pytest.approx(0.5)
    assert _score_for(0.08) == 0.0


def test_normalizer_finance_company_cash_surplus_and_expansion_guards() -> None:
    # 1. Finance-company cash surplus (e.g. Moutai interbank deposits)
    moutai_periods = [
        FinancialPeriod(
            report_period="2025-12-31",
            published_date="2026-03-31",
            known_at="2026-03-31",
            revenue=1700.0,
            operating_profit=1150.0,
            net_profit_parent=860.0,
            deducted_net_profit=860.0,
            ocf=700.0,
            capex=31.0,
            da=22.0,
            monetary_funds=516.0,
            cash_and_equivalents_end=1264.0,
            interest_income=2.0,
            short_term_debt=0.0,
            total_assets=3000.0,
            parent_equity=2500.0,
        ),
        FinancialPeriod(
            report_period="2026-09-30",
            published_date="2026-10-25",
            known_at="2026-10-25",
            period_type="Q3",
            revenue=1300.0,
            operating_profit=890.0,
            net_profit_parent=650.0,
            deducted_net_profit=650.0,
            ocf=600.0,
            capex=15.0,
            da=16.0,
            monetary_funds=499.0,
            cash_and_equivalents_end=1960.0,
            interest_income=1.5,
            short_term_debt=0.7,
            total_assets=3100.0,
            parent_equity=2700.0,
        ),
    ]
    res_m = normalize_ledger(
        CanonicalFinancialLedger(
            instrument_id="CN:600519",
            symbol="600519.SH",
            name="贵州茅台",
            market="CN",
            as_of="2026-12-25",
            archetype=AccountingArchetype.INDUSTRIAL,
            periods=moutai_periods,
        ),
        decision_at="2026-12-25",
    )
    assert res_m.clean_unrestricted_cash == pytest.approx(1960.0)
    assert res_m.clean_net_debt == pytest.approx(-1959.3)
    assert any("finance_company_cash_surplus" in n for n in res_m.notes)
    assert not any("Anomalous low cash yield" in n for n in res_m.notes)

    # 2. Structural expansion cyclical guard + maintenance capex cap + net working capital
    zijin_periods = [
        FinancialPeriod(
            report_period=f"{yr}-12-31",
            published_date=f"{yr + 1}-03-25",
            known_at=f"{yr + 1}-03-25",
            revenue=2200.0 + i * 350.0,
            operating_profit=250.0 + i * 140.0,
            net_profit_parent=150.0 + i * 90.0,
            deducted_net_profit=150.0 + i * 90.0,
            ocf=300.0 + i * 100.0,
            capex=250.0,
            da=100.0,
            monetary_funds=500.0,
            cash_and_equivalents_end=500.0,
            interest_income=15.0,
            accounts_receivable=100.0 + i * 20.0,
            inventory=200.0 + i * 30.0,
            accounts_payable=150.0 + i * 50.0,  # WC liabilities offset WC assets
            contract_liabilities=50.0 + i * 10.0,
            total_assets=3500.0,
            parent_equity=1500.0,
        )
        for i, yr in enumerate(range(2021, 2026))
    ]
    res_z = normalize_ledger(
        CanonicalFinancialLedger(
            instrument_id="CN:601899",
            symbol="601899.SH",
            name="紫金矿业",
            market="CN",
            as_of="2026-12-25",
            archetype=AccountingArchetype.CYCLICAL_COMMODITY,
            periods=zijin_periods,
        ),
        decision_at="2026-12-25",
    )
    assert any("cyclical_structural_expansion" in n for n in res_z.notes)
    assert not any(a.slot == "op_cyclical_mid_cycle_haircut" for a in res_z.adjustments)
    assert res_z.maintenance_capex == pytest.approx(125.0)
    wc_adj = next(a for a in res_z.adjustments if a.slot == "working_capital_drain")
    assert wc_adj.adjustment_amount == 0.0


def test_weekly_screener_universe_macro_counts_and_no_small_sample_alarm(tmp_path: Path) -> None:
    md = render_weekly_research_pack_markdown(
        as_of="2026-12-25",
        prev_as_of=None,
        screener_result={"summary": {"evaluated_candidates": 100, "unique_matched_count": 20}},
        watchlist_summary=[],
        featured_new=[],
        turnaround_picks=[],
        high_price_cautions=[],
        dropped_out=[],
        macro_counts={"MACRO_GLOBAL_CONSUMER": 2, "MACRO_OIL_GAS": 1},
        universe_macro_counts=None,
        featured_macro_sample_size=3,
        is_baseline=True,
    )
    assert "精选候选宏观风险分布（样本 3 支）" in md
    assert "拥挤度提示" not in md

    cands = [
        SevenTrackCandidateInput(
            ticker=f"60020{i}.SH",
            name=f"铝企{i}",
            industry="铝",
            evr_gate="PASS",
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
        for i in range(3)
    ]
    res = run_weekly_screen(cands, out_dir=tmp_path, as_of="2026-12-25")
    assert "universe_macro_counts" in res
    assert res["macro_counts_sample_size"] == len(res["featured_new"]) + len(res["turnaround_picks"])
    md_out = Path(res["markdown_file"]).read_text(encoding="utf-8")
    assert "全量命中宏观风险分布" in md_out


def test_classify_price_position_flags_pb_erosion_conflict() -> None:
    cand = SevenTrackCandidateInput(
        ticker="000488.SZ",
        name="ST晨鸣",
        industry="造纸",
        pos_52w=0.10,
        pe_pct_5y=None,
        pb_pct_5y=0.92,
    )
    label, detail = classify_price_position(cand)
    assert label == "高位警惕"
    assert "假高PB" in detail
    assert "侵蚀净资产" in detail
