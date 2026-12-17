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
