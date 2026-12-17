"""Regression & unit tests for the 20-stock report audit fixes (Areas 1-4)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.deep_research.quarterly_drift import (
    QuarterlyPoint,
    detect_quarterly_drift,
)
from equity_valuation_risk.deep_research.red_team import (
    MANDATORY_RED_TEAM_DIMENSIONS,
    RedTeamChallenge,
    RedTeamMemo,
    evaluate_red_team_gate,
)
from equity_valuation_risk.deep_research.source_authority import (
    SourceAuthorityTier,
    audit_case_sources,
    classify_source_url,
)
from equity_valuation_risk.valuation.adapters.data_builder import (
    build_valuation_input,
    infer_industry_routing,
)
from equity_valuation_risk.valuation.core.engine import run_valuation


def _minimal_dcf_payload(
    *,
    current_price: float = 100.0,
    wacc: float = 0.09,
    terminal_growth: float = 0.025,
    revenue_growth: list[float] | None = None,
    comps_pe: float = 18.0,
) -> dict[str, Any]:
    return {
        "meta": {
            "company": "TestCorp (TEST)",
            "symbol": "TEST",
            "industry": "Software",
            "valuation_date": "2026-12-16",
            "currency": "USD",
            "unit_scale": "millions",
            "listing_market": "US",
        },
        "basis": "LTM",
        "market": {
            "current_price": current_price,
            "price_date": "2026-12-16",
            "listing_market": "US",
            "trading_currency": "USD",
        },
        "financials": {
            "revenue": 10000.0,
            "ebitda": 3200.0,
            "ebit": 2800.0,
            "net_income": 2200.0,
            "depreciation_amortization": 400.0,
            "operating_cash_flow": 2500.0,
        },
        "balance_sheet": {
            "cash": 3000.0,
            "debt": 1500.0,
            "preferred": 0.0,
            "minority_interest": 0.0,
            "non_operating_assets": 0.0,
            "book_value": 8000.0,
        },
        "shares": {"basic": 300.0, "diluted": 300.0},
        "assumptions": {
            "projection_years": 5,
            "tax_rate": 0.21,
            "wacc": wacc,
            "terminal_growth": terminal_growth,
            "revenue_growth": revenue_growth or [0.10, 0.09, 0.08, 0.07, 0.06],
            "ebit_margin": [0.28, 0.28, 0.28, 0.28, 0.28],
            "da_pct_revenue": 0.04,
            "capex_pct_revenue": 0.04,
            "nwc_pct_revenue": 0.02,
        },
        "comps": {
            "metrics": {"net_income": 2200.0, "book_value": 8000.0},
            "multiples": {
                "pe": {"p25": comps_pe * 0.85, "median": comps_pe, "p75": comps_pe * 1.15},
            },
        },
        "model_weights": {"dcf": 0.6, "comps": 0.4},
    }


def _minimal_bundle(
    *,
    symbol: str,
    market: str,
    industry_name: str,
    rf: float = 0.017,
) -> dict[str, Any]:
    return {
        "provider": "unit_test",
        "symbol": symbol,
        "market": market,
        "industry_name": industry_name,
        "risk_free_rate": rf,
        "profile": {"name": f"Company {symbol}", "total_shares": 1_000_000_000.0},
        "latest_candle": {"close": 50.0, "date": "2026-12-16"},
        "fundamental_history": [{"date": "2026-12-16", "sp": 50.0, "mc": 50_000_000_000.0}],
        "fs_history": [
            {
                "date": f"{yr}-12-31",
                "revenue": 10_000_000_000.0 * (1.08 ** idx),
                "cost_of_revenue": 6_000_000_000.0 * (1.08 ** idx),
                "ebit": 2_000_000_000.0 * (1.08 ** idx),
                "net_income": 1_600_000_000.0 * (1.08 ** idx),
                "ocf": 1_800_000_000.0 * (1.08 ** idx),
                "capex": 400_000_000.0,
                "da": 350_000_000.0,
                "cash": 5_000_000_000.0,
                "debt": 1_000_000_000.0,
                "book_value": 12_000_000_000.0,
            }
            for idx, yr in enumerate((2022, 2023, 2024, 2025))
        ],
        "peers": [],
    }


# ---------------------------------------------------------------------------
# Area 1: Valuation Routing, Explicit Method Metadata & Precision
# ---------------------------------------------------------------------------


def test_area1_exchange_and_fin_infra_routing_exempt_from_pb_roe() -> None:
    """ICE, CME, HKEX, Visa, S&P Global must route to DCF+Comps rather than Bank/Insurer P/B-ROE."""
    for sym, ind in (
        ("ICE", "Finance / Investment Bankers/Brokers/Service"),
        ("CME", "Financial Services"),
        ("00388.HK", "金融服务"),
        ("SPGI", "Financials"),
        ("V", "Finance"),
    ):
        ind_model, weights, notes = infer_industry_routing(ind, symbol=sym)
        assert ind_model is None
        assert weights == {"dcf": 0.6, "comps": 0.4}
        assert any("P/B-ROE" in n for n in notes)

    # Traditional banks/insurers still route to financials P/B-ROE
    ind_bank, w_bank, _ = infer_industry_routing("股份制银行", symbol="01398.HK")
    assert ind_bank == "financials"
    assert w_bank == {"industry": 0.65, "comps": 0.35}


def test_area1_explicit_method_label_and_two_decimal_precision() -> None:
    """Target price is rounded to 2 decimals, upside to 4 decimals, and primary_method is explicit."""
    payload = _minimal_dcf_payload(current_price=123.45)
    summary, _ = run_valuation(payload, generate_charts=False)
    mo = summary["market_outputs"]

    assert mo["primary_method"] == "DCF_COMPS_BLENDED"
    assert mo["valuation_method_label"] == "DCF + Comps"
    assert mo["target_price"] == round(mo["target_price"], 2)
    assert mo["raw_target_price"] is not None
    assert mo["upside"] == round(mo["upside"], 4)
    # Verify no 15-decimal leak in serialized string representation
    tp_str = f"{mo['target_price']}"
    assert len(tp_str.split(".")[1]) <= 2 if "." in tp_str else True


# ---------------------------------------------------------------------------
# Area 2: WACC Floor, Conservative Target, Forward Guidance Override, 2.0x Divergence
# ---------------------------------------------------------------------------


def test_area2_market_wacc_floor_applied_for_cn_hk_us_and_exempt_for_utilities() -> None:
    """Auto-built non-utility CN/HK/US payloads enforce market WACC floors; utilities use lower 7.0% floor."""
    cn_inp = build_valuation_input(
        _minimal_bundle(symbol="300750.SZ", market="CN", industry_name="电力设备-电池", rf=0.017)
    )
    def _calc_wacc(inp: dict[str, Any]) -> float:
        coc = inp["assumptions"]["cost_of_capital"]
        ke = coc["risk_free_rate"] + coc["beta"] * coc["equity_risk_premium"]
        dw = coc["target_debt_weight"]
        return float(ke * (1.0 - dw) + coc["cost_of_debt"] * (1.0 - inp["assumptions"]["tax_rate"]) * dw)

    assert _calc_wacc(cn_inp) >= 0.0849

    hk_inp = build_valuation_input(
        _minimal_bundle(symbol="06690.HK", market="HK", industry_name="家用电器", rf=0.025)
    )
    assert _calc_wacc(hk_inp) >= 0.0899

    util_inp = build_valuation_input(
        _minimal_bundle(symbol="600900.SH", market="CN", industry_name="公用事业-电力", rf=0.017)
    )
    assert _calc_wacc(util_inp) >= 0.0699


def test_area2_conservative_target_and_forward_guidance_override() -> None:
    """Forward guidance >5pct below base overrides Year-1 growth; conservative target < base target."""
    base_payload = _minimal_dcf_payload(revenue_growth=[0.20, 0.18, 0.15, 0.12, 0.10])
    base_summary, _ = run_valuation(base_payload, generate_charts=False)

    fg_payload = _minimal_dcf_payload(revenue_growth=[0.20, 0.18, 0.15, 0.12, 0.10])
    fg_payload["assumptions"]["forward_guidance_revenue_growth"] = 0.04
    fg_summary, _ = run_valuation(fg_payload, generate_charts=False)

    assert fg_summary["assumptions_applied"]["revenue_growth"][0] == pytest.approx(0.04)
    assert "forward_guidance_override" in fg_summary["assumption_notes"]
    assert any("FORWARD_GUIDANCE_OVERRIDE" in info for info in fg_summary["issues"]["info"])
    assert fg_summary["market_outputs"]["target_price"] < base_summary["market_outputs"]["target_price"]

    # Conservative stress-test target price (WACC +100bp, g -50bp) must be lower than base target
    mo = fg_summary["market_outputs"]
    assert mo["conservative_target_price"] is not None
    assert mo["conservative_target_price"] < mo["target_price"]


def test_area2_method_divergence_triggers_above_2x() -> None:
    """DCF vs Comps divergence ratio between 2.0x and 2.5x now emits METHOD_DIVERGENCE warning."""
    # DCF equity ~36,000; set comps PE so comps equity is ~80,000 (~2.2x DCF)
    payload = _minimal_dcf_payload(current_price=150.0, comps_pe=46.0)
    summary, _ = run_valuation(payload, generate_charts=False)
    ratio = summary["market_outputs"].get("method_divergence_ratio")
    assert ratio is not None and 2.0 < ratio < 2.6
    assert any("METHOD_DIVERGENCE" in w for w in summary["issues"]["warnings"])
    assert summary["qc_status"] == "PASS_WITH_ISSUES"


# ---------------------------------------------------------------------------
# Area 3: Cross-Engine QA Gate & Source Authority
# ---------------------------------------------------------------------------


def test_area3_source_authority_classifier_and_audit() -> None:
    """Official filings classify as T1; Business Quant / Substack / Sohu classify as T3."""
    assert classify_source_url("https://www.sec.gov/Archives/edgar/data/1/10k.htm").tier == SourceAuthorityTier.TIER_1_PRIMARY
    assert classify_source_url("https://www.cninfo.com.cn/new/disclosure/detail?stockCode=300750").tier == SourceAuthorityTier.TIER_1_PRIMARY
    assert classify_source_url("https://www1.hkexnews.hk/listedco/listconews/sehk/2026/001.pdf").tier == SourceAuthorityTier.TIER_1_PRIMARY
    assert classify_source_url("https://ir.theice.com/press/news-details/2026/q3").tier == SourceAuthorityTier.TIER_1_PRIMARY
    assert classify_source_url("https://www.reuters.com/markets/deals/ice-q3").tier == SourceAuthorityTier.TIER_2_SECONDARY
    assert classify_source_url("https://businessquant.com/catl-margins").tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY
    assert classify_source_url("https://longyield.substack.com/p/vz-note").tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY
    assert classify_source_url("https://nextgcomm.com/verizon-5g").tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY
    assert classify_source_url("https://www.sohu.com/a/123456").tier == SourceAuthorityTier.TIER_3_LOW_AUTHORITY

    audit = audit_case_sources(
        [
            "https://www.cninfo.com.cn/new/disclosure/detail?stockCode=300750",
            "https://businessquant.com/catl-margins",
        ],
        action_rating="BUY",
    )
    assert audit.tier_1_count == 1
    assert audit.tier_3_count == 1
    assert not audit.meets_primary_threshold  # BUY requires >= 2 Tier-1 sources


def test_area3_qa_propagates_v10_warnings_and_blocks_ice_style_inversion(tmp_path: Path) -> None:
    """run_qa must propagate v10.4 warnings, flag BUY vs negative upside inversion, and flag T3 sources."""
    case_dir = tmp_path / "case_20261216_ICE"
    (case_dir / "integrated").mkdir(parents=True)

    # Simulate ICE-style valuation result with negative upside & warning
    (case_dir / "valuation_v10_4_result.json").write_text(
        json.dumps(
            {
                "qc_status": "PASS_WITH_ISSUES",
                "market_outputs": {"target_price": 54.06, "current_price": 175.50, "upside": -0.692},
                "historical_anchor": {"composite_price_range": {"mid_p50": 130.0, "high_p90": 165.0}},
                "issues": {
                    "errors": [],
                    "warnings": ["METHOD_DIVERGENCE: P/B-ROE diverges sharply from DCF."],
                },
            }
        ),
        encoding="utf-8",
    )
    (case_dir / "subjective_thesis.json").write_text(
        json.dumps(
            {
                "symbol": "ICE",
                "ic_recommendation": "BUY",
                "conviction": "High",
                "key_sources": [
                    {"title": "Blog note", "url": "https://longyield.substack.com/p/ice-deep-dive"},
                ],
            }
        ),
        encoding="utf-8",
    )

    report = run_qa(case_dir, skip_cpe=True, write_report=False)
    descriptions = [i["description"] for i in report["issues"]]
    assert report["qa_verdict"] == "Fail"
    assert any("VALUATION_WARNING" in d for d in descriptions)
    assert any("IC_VALUATION_INVERSION" in d for d in descriptions)
    assert any("LOW_AUTHORITY_SOURCES" in d for d in descriptions)
    assert any("INSUFFICIENT_PRIMARY_SOURCES" in d for d in descriptions)


# ---------------------------------------------------------------------------
# Area 4: Quarterly Drift Detection & Physically Isolated Red-Team Gate
# ---------------------------------------------------------------------------


def test_area4_catl_style_quarterly_drift_alerts() -> None:
    """CATL-style Q3 gross margin 3Y low, profit decel >15pct vs YTD, and >35% drawdown all trigger."""
    quarters = [
        QuarterlyPoint("2025-09-30", revenue=92_000.0, gross_profit=23_000.0, net_income=13_100.0),
        QuarterlyPoint("2025-12-31", revenue=98_000.0, gross_profit=24_500.0, net_income=14_000.0),
        QuarterlyPoint("2026-03-31", revenue=88_000.0, gross_profit=21_560.0, net_income=12_500.0),
        QuarterlyPoint("2026-06-30", revenue=95_000.0, gross_profit=22_800.0, net_income=15_500.0),
        # Q3 2026: GM drops to 20.69% (lowest in window), NI YoY = 15000 / 13100 - 1 = +14.5% vs YTD +36.0%
        QuarterlyPoint("2026-09-30", revenue=100_000.0, gross_profit=20_690.0, net_income=15_000.0),
    ]
    res = detect_quarterly_drift(
        quarters,
        ytd_net_income_yoy=0.36,
        current_price=210.0,
        high_52w=410.0,
    )
    codes = {a["code"] for a in res["alerts"]}
    assert "SQ_GROSS_MARGIN_3Y_LOW" in codes
    assert "SQ_PROFIT_DECEL_VS_YTD" in codes
    assert "DRAWDOWN_FROM_52W_HIGH" in codes
    assert res["has_high_severity_alert"] is True


def test_area4_red_team_physical_isolation_and_rating_cap() -> None:
    """red_team.py must not import cpe, and unresolved high challenges must cap BUY to HOLD."""
    rt_source = Path("src/equity_valuation_risk/deep_research/red_team.py").read_text(encoding="utf-8")
    tree = ast.parse(rt_source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "cpe" not in alias.name.lower()
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "cpe" not in mod.lower()

    # Unresolved policy cliff (e.g. 2027-01 battery export tax rebate cancellation) blocks BUY
    memo_fail = RedTeamMemo(
        symbol="300750.SZ",
        as_of_date="2026-12-16",
        challenges=(
            RedTeamChallenge(
                dimension="single_quarter_deterioration",
                severity="high",
                thesis_breaker="Q3 gross margin hit 20.69% 3-year low.",
                rebuttal="Temporary product mix shift.",
                rebuttal_evidence_urls=("https://www.sohu.com/a/999",),  # T3 only -> insufficient!
                resolved=True,
            ),
            RedTeamChallenge(
                dimension="policy_tax_tariff_cliff",
                severity="critical",
                thesis_breaker="2027-01 battery export tax rebate full cancellation.",
                resolved=False,
            ),
        ),
    )
    gate_fail = evaluate_red_team_gate(memo_fail, proposed_rating="BUY")
    assert gate_fail["gate_passed"] is False
    assert gate_fail["effective_rating_cap"] == "HOLD"
    assert len(gate_fail["blocking_reasons"]) >= 2

    # Fully addressed 4 dimensions with Tier-1 primary evidence passes gate
    memo_pass = RedTeamMemo(
        symbol="300750.SZ",
        as_of_date="2026-12-16",
        challenges=tuple(
            RedTeamChallenge(
                dimension=dim,
                severity="high",
                thesis_breaker=f"Challenge for {dim}",
                rebuttal="Quantified impact within sensitivity margin of safety.",
                rebuttal_evidence_urls=("https://www.cninfo.com.cn/new/disclosure/detail?stockCode=300750",),
                resolved=True,
            )
            for dim in MANDATORY_RED_TEAM_DIMENSIONS
        ),
    )
    gate_pass = evaluate_red_team_gate(memo_pass, proposed_rating="BUY")
    assert gate_pass["gate_passed"] is True
    assert gate_pass["effective_rating_cap"] == "BUY"


# ---------------------------------------------------------------------------
# Second-Pass Hardening Regression Tests (Loopholes 1-4)
# ---------------------------------------------------------------------------


def test_second_pass_generic_portal_urls_do_not_satisfy_t1_threshold() -> None:
    """Generic portal/homepage/search URLs on T1 domains must be flagged and excluded from specific T1 count."""
    generic_urls = [
        "https://www.mof.gov.cn/",
        "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh",
        "https://www.szse.cn/disclosure/listed/notice/index.html",
        "https://investor.salesforce.com/",
    ]
    for url in generic_urls:
        cls = classify_source_url(url)
        assert cls.tier == SourceAuthorityTier.TIER_1_PRIMARY
        assert cls.is_generic_portal is True

    audit_portal = audit_case_sources(generic_urls, action_rating="BUY")
    assert audit_portal.tier_1_specific_count == 0
    assert len(audit_portal.generic_portal_urls) == 4
    assert audit_portal.meets_primary_threshold is False

    # Specific filing URLs pass
    specific_urls = [
        "https://www.sec.gov/Archives/edgar/data/882184/000088218426000197/dhi2026ars.pdf",
        "https://investor.drhorton.com/news-and-events/press-releases/2026/10-29-2026-103058484",
    ]
    audit_spec = audit_case_sources(specific_urls, action_rating="BUY")
    assert audit_spec.tier_1_specific_count == 2
    assert audit_spec.generic_portal_urls == ()
    assert audit_spec.meets_primary_threshold is True


def test_second_pass_quarterly_drift_distinguishes_operating_margin_and_no_data() -> None:
    """Operating margin proxy must not masquerade as gross margin; empty quarters sets NO_QUARTERLY_DATA."""
    empty_res = detect_quarterly_drift([])
    assert empty_res["coverage_status"] == "NO_QUARTERLY_DATA"

    quarters = [
        QuarterlyPoint("2025-12-31", revenue=100.0, gross_profit=20.0),
        QuarterlyPoint("2026-03-31", revenue=100.0, gross_profit=19.0),
        QuarterlyPoint("2026-06-30", revenue=100.0, gross_profit=18.0),
        QuarterlyPoint("2026-09-30", revenue=100.0, gross_profit=12.0),
    ]
    opm_res = detect_quarterly_drift(quarters, margin_metric="operating_margin")
    assert opm_res["latest_gross_margin"] is None
    assert opm_res["latest_operating_margin"] == pytest.approx(0.12)
    assert any(a["code"] == "SQ_OPERATING_MARGIN_3Y_LOW" for a in opm_res["alerts"])


def test_second_pass_qa_flags_stale_prose_and_rdcf_misalignment(tmp_path: Path) -> None:
    """run_qa must detect stale target prices/ratings in prose, generic portals, and valuation_aligned=False."""
    case_dir = tmp_path / "case_stale_prose"
    (case_dir / "integrated").mkdir(parents=True)
    (case_dir / "valuation_v10_4_result.json").write_text(
        json.dumps(
            {
                "qc_status": "PASS",
                "market_outputs": {
                    "target_price": 36.59,
                    "current_price": 27.36,
                    "upside": 0.3374,
                    "valuation_aligned": False,
                    "valuation_aligned_reason": "Reverse DCF implied CAGR exceeds base growth by >5pct.",
                },
                "issues": {"errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    (case_dir / "subjective_thesis.json").write_text(
        json.dumps(
            {
                "symbol": "000999.SZ",
                "ic_recommendation": "WATCH",
                "conviction": "Medium",
                "core_thesis_summary": "维持高信念 BUY，目标价 39.66 元。",
                "key_sources": [{"url": "https://www.szse.cn/disclosure/listed/notice/index.html"}],
            }
        ),
        encoding="utf-8",
    )
    report = run_qa(case_dir, skip_cpe=True, write_report=False)
    descs = [i["description"] for i in report["issues"]]
    assert any("THESIS_PROSE_STALE_TARGET" in d for d in descs)
    assert any("THESIS_PROSE_RATING_CONFLICT" in d for d in descs)
    assert any("VALUATION_RDCF_MISALIGNED" in d for d in descs)
    assert any("GENERIC_PORTAL_SOURCE" in d for d in descs)


def test_ic_portfolio_ranker_separates_core_buy_from_traps(tmp_path: Path) -> None:
    """Clean high-MOS quality stock ranks TIER_A_CORE_BUY while SQ-deteriorating stock is demoted to TIER_C_WATCH."""
    from equity_valuation_risk.deep_research.ic_portfolio_ranker import (
        rank_ic_portfolio,
    )

    clean_dir = tmp_path / "case_CLEAN"
    for sub in ("financial_quality", "integrated", "normalized"):
        (clean_dir / sub).mkdir(parents=True)
    (clean_dir / "valuation_v10_4_result.json").write_text(
        json.dumps(
            {
                "meta": {"symbol": "CLEAN", "listing_market": "US"},
                "currency": "USD",
                "market_outputs": {
                    "current_price": 100.0,
                    "target_price": 145.0,
                    "conservative_target_price": 130.0,
                    "upside": 0.45,
                    "conservative_upside": 0.30,
                    "valuation_aligned": True,
                },
                "reverse_dcf": {"implied_revenue_cagr": -0.05, "base_avg_revenue_growth": 0.08},
                "issues": {"errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    (clean_dir / "subjective_thesis.json").write_text(
        json.dumps({"symbol": "CLEAN", "name": "CleanCo", "ic_recommendation": "BUY", "conviction": "High"}),
        encoding="utf-8",
    )
    (clean_dir / "financial_quality" / "verdict.json").write_text(
        json.dumps({"grade": "A", "overall_score": 0.88}), encoding="utf-8"
    )
    (clean_dir / "integrated" / "qa_report.json").write_text(
        json.dumps({"qa_verdict": "Pass", "severity_counts": {"Critical": 0, "Warning": 0}}), encoding="utf-8"
    )
    (clean_dir / "normalized" / "quarterly_drift.json").write_text(
        json.dumps({"has_high_severity_alert": False, "alerts": []}), encoding="utf-8"
    )

    trap_dir = tmp_path / "case_TRAP"
    for sub in ("financial_quality", "integrated", "normalized"):
        (trap_dir / sub).mkdir(parents=True)
    (trap_dir / "valuation_v10_4_result.json").write_text(
        json.dumps(
            {
                "meta": {"symbol": "TRAP", "listing_market": "CN"},
                "currency": "CNY",
                "market_outputs": {
                    "current_price": 100.0,
                    "target_price": 195.0,
                    "conservative_target_price": 170.0,
                    "upside": 0.95,
                    "conservative_upside": 0.70,
                    "valuation_aligned": True,
                },
                "issues": {"errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    (trap_dir / "subjective_thesis.json").write_text(
        json.dumps({"symbol": "TRAP", "name": "TrapCo", "ic_recommendation": "BUY", "conviction": "High"}),
        encoding="utf-8",
    )
    (trap_dir / "financial_quality" / "verdict.json").write_text(
        json.dumps({"grade": "A", "overall_score": 0.85}), encoding="utf-8"
    )
    (trap_dir / "integrated" / "qa_report.json").write_text(
        json.dumps({"qa_verdict": "Pass with Issues", "severity_counts": {"Critical": 0, "Warning": 1}}), encoding="utf-8"
    )
    (trap_dir / "normalized" / "quarterly_drift.json").write_text(
        json.dumps({"has_high_severity_alert": True, "alerts": [{"code": "SQ_PROFIT_DECEL_VS_YTD"}]}), encoding="utf-8"
    )

    ranked = rank_ic_portfolio([trap_dir, clean_dir])
    assert ranked["ranked_candidates"][0]["symbol"] == "CLEAN"
    assert ranked["ranked_candidates"][0]["decision_tier"] == "TIER_A_CORE_BUY"
    assert ranked["ranked_candidates"][1]["symbol"] == "TRAP"
    assert ranked["ranked_candidates"][1]["decision_tier"] == "TIER_C_WATCH"
