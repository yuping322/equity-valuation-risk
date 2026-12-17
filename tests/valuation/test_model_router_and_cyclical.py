"""Tests for valuation model routing, P90 guardrails, cyclical normalization, and cliff detection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    MarketSnapshot,
)
from equity_valuation_risk.valuation.core.cyclical_normalizer import (
    evaluate_forward_cliff,
    normalize_cyclical_earnings,
)
from equity_valuation_risk.valuation.core.model_router import (
    ValuationRoute,
    apply_historical_sanity_guardrail,
    resolve_valuation_route,
)


def _make_fy_ledger(
    *,
    symbol: str,
    name: str,
    yearly_rev_and_margin: list[tuple[int, float, float]],
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    market: str = "US",
    as_of: str = "2026-12-16",
    market_cap: float = 100_000.0,
    sw_l3_industry: str = "",
) -> CanonicalFinancialLedger:
    periods = [
        FinancialPeriod(
            report_period=f"{yr}-12-31",
            published_date=f"{yr + 1}-03-15",
            known_at=f"{yr + 1}-03-15",
            revenue=rev,
            operating_profit=rev * margin,
        )
        for yr, rev, margin in yearly_rev_and_margin
    ]
    return CanonicalFinancialLedger(
        instrument_id=symbol,
        symbol=symbol,
        name=name,
        market=market,
        as_of=as_of,
        archetype=archetype,
        periods=periods,
        market_data=MarketSnapshot(
            as_of=as_of,
            price=50.0,
            shares_outstanding=2000.0,
            market_cap=market_cap,
            sw_l3_industry=sw_l3_industry,
        ),
    )


class TestModelRouter:
    def test_ice_financial_infrastructure_overrides_financial_archetype(self) -> None:
        ledger = _make_fy_ledger(
            symbol="ICE",
            name="Intercontinental Exchange",
            yearly_rev_and_margin=[(2024, 9200.0, 0.48), (2025, 9800.0, 0.50)],
            archetype=AccountingArchetype.FINANCIAL,
        )
        route = resolve_valuation_route(
            {"symbol": "ICE", "gics_sector": "Financials", "archetype": "FINANCIAL"},
            ledger=ledger,
        )
        assert isinstance(route, ValuationRoute)
        assert route.primary_model == "owner_earnings_dcf"
        assert route.disable_pb_roe is True
        assert route.require_cyclical_norm is False
        assert route.display_label == "DCF (Fin-Infra)"
        assert "ICE" in route.rationale

    @pytest.mark.parametrize(
        "symbol",
        [
            "CME",
            "NDAQ",
            "SPGI",
            "MCO",
            "MSCI",
            "FDS",
            "LSEG",
            "LSEG.L",
            "DB1",
            "DB1.DE",
            "00388.HK",
            "00388",
            "388.HK",
            "NYSE:ICE",
        ],
    )
    def test_fin_infra_whitelist_variants(self, symbol: str) -> None:
        route = resolve_valuation_route({"symbol": symbol, "archetype": "FINANCIAL"})
        assert route.primary_model == "owner_earnings_dcf"
        assert route.disable_pb_roe is True
        assert route.display_label == "DCF (Fin-Infra)"

    def test_fin_infra_by_archetype_and_industry(self) -> None:
        by_arch = resolve_valuation_route({"symbol": "TMX", "archetype": "FINANCIAL_INFRASTRUCTURE"})
        assert by_arch.primary_model == "owner_earnings_dcf"
        assert by_arch.disable_pb_roe is True
        assert by_arch.display_label == "DCF (Fin-Infra)"

        by_ind = resolve_valuation_route(
            {
                "symbol": "ENX.PA",
                "gics_sector": "Financials",
                "gics_sub_industry": "Financial Exchanges & Data",
            }
        )
        assert by_ind.primary_model == "owner_earnings_dcf"
        assert by_ind.disable_pb_roe is True
        assert by_ind.display_label == "DCF (Fin-Infra)"

    def test_icbc_bank_routes_to_pb_roe(self) -> None:
        ledger = _make_fy_ledger(
            symbol="601398.SH",
            name="ICBC",
            yearly_rev_and_margin=[(2024, 800_000.0, 0.45), (2025, 810_000.0, 0.44)],
            archetype=AccountingArchetype.FINANCIAL,
            market="CN",
            sw_l3_industry="国有大型银行",
        )
        route = resolve_valuation_route(
            {"symbol": "601398.SH", "industry": "Diversified Banks"},
            ledger=ledger,
        )
        assert route.primary_model == "pb_roe"
        assert route.display_label == "P/B-ROE"
        assert route.disable_pb_roe is False
        assert route.require_cyclical_norm is False

    def test_insurance_routes_to_pb_roe(self) -> None:
        route = resolve_valuation_route(
            {"symbol": "2318.HK", "gics_industry": "Life & Health Insurance"}
        )
        assert route.primary_model == "pb_roe"
        assert route.display_label == "P/B-ROE"
        assert route.disable_pb_roe is False

    def test_cyclical_commodity_routing_by_keywords_archetype_and_margin_std(self) -> None:
        # 1. Industry keyword (Yunlv aluminum)
        r_yunlv = resolve_valuation_route({"symbol": "000807.SZ", "sw_l3_industry": "电解铝"})
        assert r_yunlv.primary_model == "mid_cycle_dcf"
        assert r_yunlv.require_cyclical_norm is True
        assert r_yunlv.display_label == "Mid-Cycle DCF"

        # 2. Archetype (CNOOC)
        r_cnooc = resolve_valuation_route(
            {"symbol": "00883.HK", "archetype": "CYCLICAL_COMMODITY"}
        )
        assert r_cnooc.primary_model == "mid_cycle_dcf"
        assert r_cnooc.require_cyclical_norm is True
        assert r_cnooc.display_label == "Mid-Cycle DCF"

        # 3. 10Y op_margin std > 0.08 from ledger without commodity keywords
        volatile_ledger = _make_fy_ledger(
            symbol="VOLX",
            name="Volatile Cyclical Corp",
            yearly_rev_and_margin=[
                (2016, 1000.0, 0.02),
                (2017, 1100.0, 0.05),
                (2018, 1200.0, 0.14),
                (2019, 1050.0, 0.03),
                (2020, 950.0, -0.02),
                (2021, 1400.0, 0.24),
                (2022, 1500.0, 0.28),
                (2023, 1300.0, 0.10),
                (2024, 1450.0, 0.21),
                (2025, 1600.0, 0.26),
            ],
        )
        r_vol = resolve_valuation_route(
            {"symbol": "VOLX", "industry": "Industrial Manufacturing"},
            ledger=volatile_ledger,
        )
        assert r_vol.primary_model == "mid_cycle_dcf"
        assert r_vol.require_cyclical_norm is True
        assert "op_margin std" in r_vol.rationale

    def test_default_non_financial_routes_to_owner_earnings_dcf(self) -> None:
        stable_ledger = _make_fy_ledger(
            symbol="ADBE",
            name="Adobe Inc.",
            yearly_rev_and_margin=[
                (2020, 12_868.0, 0.33),
                (2021, 15_785.0, 0.37),
                (2022, 17_606.0, 0.35),
                (2023, 19_409.0, 0.34),
                (2024, 21_505.0, 0.36),
                (2025, 23_700.0, 0.36),
            ],
        )
        route = resolve_valuation_route(
            {"symbol": "ADBE", "gics_industry": "Application Software"},
            ledger=stable_ledger,
        )
        assert route.primary_model == "owner_earnings_dcf"
        assert route.display_label == "DCF"
        assert route.disable_pb_roe is False
        assert route.require_cyclical_norm is False


class TestHistoricalSanityGuardrail:
    def test_vz_p90_guardrail_triggers_and_caps_target(self) -> None:
        # VZ lesson: DCF outputs $72 on EPS $4.50 -> implied 16.0x PE vs hist P90 12.5x
        # Threshold = 12.5 * 1.10 = 13.75x; 16.0 > 13.75 -> warn & cap at 12.5 * 4.50 = 56.25
        res = apply_historical_sanity_guardrail(
            raw_target_price=72.0,
            current_price=42.0,
            hist_p50=10.0,
            hist_p90=12.5,
            metric_per_share=4.50,
            metric_name="PE",
        )
        assert res["over_p90_warning"] is True
        assert res["implied_multiple"] == pytest.approx(16.0)
        assert res["p90_warning_threshold"] == pytest.approx(13.75)
        assert res["prudent_target_price"] == pytest.approx(56.25)
        assert res["p50_anchor_price"] == pytest.approx(45.0)
        assert res["haircut_pct"] == pytest.approx((72.0 - 56.25) / 72.0)
        assert "16.00x" in res["warning_message"]

    def test_icbc_pb_p90_guardrail(self) -> None:
        # ICBC lesson: BVPS 10.50, hist P90 P/B 0.80x -> threshold 0.88x
        res = apply_historical_sanity_guardrail(
            raw_target_price=10.50,
            current_price=6.50,
            hist_p50=0.60,
            hist_p90=0.80,
            metric_per_share=10.50,
            metric_name="PB",
        )
        assert res["over_p90_warning"] is True
        assert res["implied_multiple"] == pytest.approx(1.0)
        assert res["prudent_target_price"] == pytest.approx(8.40)

    def test_within_p90_buffer_does_not_warn_or_cap(self) -> None:
        # Implied PE = 13.0x vs hist_p90 12.0x -> threshold 13.2x -> no warning
        res = apply_historical_sanity_guardrail(
            raw_target_price=130.0,
            current_price=110.0,
            hist_p50=9.5,
            hist_p90=12.0,
            metric_per_share=10.0,
            metric_name="PE",
        )
        assert res["over_p90_warning"] is False
        assert res["prudent_target_price"] == pytest.approx(130.0)
        assert res["haircut_pct"] == pytest.approx(0.0)
        assert res["warning_message"] == ""

    def test_missing_hist_p90_or_invalid_metric_per_share(self) -> None:
        res = apply_historical_sanity_guardrail(
            raw_target_price=60.0,
            current_price=50.0,
            hist_p50=None,
            hist_p90=None,
            metric_per_share=4.0,
        )
        assert res["over_p90_warning"] is False
        assert res["prudent_target_price"] == pytest.approx(60.0)

        res_neg = apply_historical_sanity_guardrail(
            raw_target_price=60.0,
            current_price=50.0,
            hist_p90=15.0,
            metric_per_share=-1.0,
        )
        assert res_neg["over_p90_warning"] is False
        assert res_neg["implied_multiple"] is None
        assert res_neg["prudent_target_price"] == pytest.approx(60.0)


class TestCyclicalNormalizer:
    def test_yunlv_peak_earnings_normalization_and_scenarios(self) -> None:
        # 8-year aluminum cycle where FY2025 is a peak-margin year
        yunlv = _make_fy_ledger(
            symbol="000807.SZ",
            name="Yunnan Aluminium (云铝股份)",
            market="CN",
            market_cap=50_000.0,
            yearly_rev_and_margin=[
                (2018, 22_000.0, 0.02),
                (2019, 24_000.0, 0.04),
                (2020, 29_500.0, 0.06),
                (2021, 41_600.0, 0.11),
                (2022, 48_400.0, 0.12),
                (2023, 42_600.0, 0.11),
                (2024, 52_000.0, 0.13),
                (2025, 56_000.0, 0.18),
            ],
        )
        scenarios = {
            "bear": {
                "price": 17_500.0,
                "unit_cost": 15_500.0,
                "volume": 3.0,
                "tax_rate": 0.15,
                "da": 1_500.0,
                "capex": 2_000.0,
                "annual_dividend": 1_800.0,
            },
            "base": {
                "price": 20_000.0,
                "unit_cost": 15_500.0,
                "volume": 3.0,
                "tax_rate": 0.15,
                "da": 1_500.0,
                "capex": 2_000.0,
                "annual_dividend": 1_800.0,
            },
            "bull": {
                "price": 22_500.0,
                "unit_cost": 15_500.0,
                "volume": 3.0,
                "tax_rate": 0.15,
                "da": 1_500.0,
                "capex": 2_000.0,
                "annual_dividend": 1_800.0,
            },
        }
        res = normalize_cyclical_earnings(
            yunlv,
            decision_at="2026-12-16",
            commodity_scenarios=scenarios,
            cost_curve_quartile=1,
        )
        assert res["fy_count"] == 8
        assert res["mid_cycle_margin"] == pytest.approx(0.11)
        assert res["current_margin"] == pytest.approx(0.18)
        assert res["peak_earnings_flag"] is True
        assert res["mid_cycle_ebit"] == pytest.approx(56_000.0 * 0.11)
        assert res["mid_cycle_ebit"] < res["current_ebit"]
        assert res["ebit_haircut_pct"] == pytest.approx((0.18 - 0.11) / 0.18)
        assert res["cost_curve_quartile"] == 1
        assert res["cost_curve_label"] == "Q1_LOW_COST_LEADER"

        # Bear FCF: (17500 - 15500) * 3.0 * (1 - 0.15) + 1500 - 2000 = 4600 >= 1800
        assert res["commodity_scenarios"]["bear"]["fcf"] == pytest.approx(4600.0)
        assert res["dividend_floor_check"]["bear_fcf_positive"] is True
        assert res["dividend_floor_check"]["bear_dividend_covered"] is True
        assert res["dividend_floor_check"]["dividend_floor_holds"] is True

    def test_cnooc_oil_cycle_and_bear_dividend_floor_failure(self) -> None:
        # 10Y oil & gas cycle; also test PIT cutoff excluding a future 2026 period
        cnooc = _make_fy_ledger(
            symbol="00883.HK",
            name="CNOOC",
            market="HK",
            market_cap=800_000.0,
            yearly_rev_and_margin=[
                (2016, 146_000.0, 0.01),
                (2017, 186_000.0, 0.19),
                (2018, 227_000.0, 0.33),
                (2019, 233_000.0, 0.36),
                (2020, 155_000.0, 0.22),
                (2021, 246_000.0, 0.39),
                (2022, 422_000.0, 0.45),
                (2023, 416_000.0, 0.41),
                (2024, 430_000.0, 0.43),
                (2025, 440_000.0, 0.46),
            ],
        )
        # Append a future period known only in 2027-03-20 (must be ignored at 2026-12-16)
        cnooc.periods.append(
            FinancialPeriod(
                report_period="2026-12-31",
                published_date="2027-03-20",
                known_at="2027-03-20",
                revenue=500_000.0,
                operating_profit=50_000.0,
            )
        )
        res = normalize_cyclical_earnings(
            cnooc,
            decision_at="2026-12-16",
            commodity_scenarios={
                "Bear": {"fcf": 45_000.0, "annual_dividend": 60_000.0},
                "Base": {"fcf": 100_000.0, "annual_dividend": 60_000.0},
                "Bull": {"fcf": 150_000.0, "annual_dividend": 60_000.0},
            },
            cost_curve_quartile=1,
        )
        assert res["fy_years"] == list(range(2016, 2026))
        assert res["peak_earnings_flag"] is True
        assert res["mid_cycle_margin"] == pytest.approx((0.36 + 0.39) / 2.0)
        assert res["mid_cycle_ebit"] == pytest.approx(440_000.0 * 0.375)
        assert res["dividend_floor_check"]["bear_fcf_positive"] is True
        assert res["dividend_floor_check"]["bear_dividend_covered"] is False
        assert res["dividend_floor_check"]["dividend_floor_holds"] is False

    def test_trough_earnings_does_not_inflate_mid_cycle_ebit(self) -> None:
        trough = _make_fy_ledger(
            symbol="STEEL",
            name="Trough Steel Co",
            yearly_rev_and_margin=[
                (2019, 10_000.0, 0.12),
                (2020, 10_000.0, 0.10),
                (2021, 12_000.0, 0.18),
                (2022, 11_000.0, 0.11),
                (2023, 10_500.0, 0.09),
                (2024, 10_000.0, 0.08),
                (2025, 9_500.0, 0.03),
            ],
        )
        res = normalize_cyclical_earnings(trough, decision_at="2026-12-16")
        assert res["peak_earnings_flag"] is False
        assert res["mid_cycle_ebit"] == pytest.approx(9_500.0 * 0.03)
        assert res["ebit_haircut_pct"] == pytest.approx(0.0)


class TestForwardCliffDetector:
    def test_adbe_fy27_arr_guidance_cliff(self) -> None:
        # ADBE: 3Y rev CAGR ~11% (FY22->FY25), FY27 ARR/rev guidance 3% (< 50% of 11%)
        adbe = _make_fy_ledger(
            symbol="ADBE",
            name="Adobe Inc.",
            yearly_rev_and_margin=[
                (2022, 17_606.0, 0.35),
                (2023, 19_409.0, 0.34),
                (2024, 21_505.0, 0.36),
                (2025, 24_080.0, 0.36),
            ],
        )
        # Attach optional guidance attribute dynamically (without altering ledger schema)
        adbe.guidance_next_fy_rev_growth = 0.03  # type: ignore[attr-defined]

        res = evaluate_forward_cliff(adbe, decision_at="2026-12-16")
        expected_cagr = (24_080.0 / 17_606.0) ** (1.0 / 3.0) - 1.0
        assert res["hist_3y_rev_cagr"] == pytest.approx(expected_cagr)
        assert res["forward_guidance_cliff"] is True
        assert res["loe_cliff_warning"] is False
        assert res["any_cliff_detected"] is True
        assert res["terminal_multiple_haircut_pct"] == pytest.approx(0.25)
        assert res["explicit_growth_cap"] == pytest.approx(0.03)
        assert res["dcf_haircut_recommendations"]["terminal_multiple_haircut_pct"] == pytest.approx(
            0.25
        )
        assert res["dcf_haircut_recommendations"]["explicit_growth_cap"] == pytest.approx(0.03)

    def test_pfe_contraction_and_loe_cliff(self) -> None:
        # PFE: FY27 revenue contraction (-5%) + 5Y LOE revenue at risk 28% (>= 20%)
        pfe = _make_fy_ledger(
            symbol="PFE",
            name="Pfizer Inc.",
            yearly_rev_and_margin=[
                (2022, 100_330.0, 0.38),
                (2023, 58_496.0, 0.10),
                (2024, 63_627.0, 0.18),
                (2025, 62_000.0, 0.19),
            ],
        )
        pfe.guidance_next_fy_rev_growth = -0.05  # type: ignore[attr-defined]
        pfe.loe_5y_revenue_at_risk_pct = 0.28  # type: ignore[attr-defined]

        res = evaluate_forward_cliff(pfe, decision_at="2026-12-16")
        assert res["forward_guidance_cliff"] is True
        assert res["loe_cliff_warning"] is True
        assert res["any_cliff_detected"] is True
        assert res["terminal_multiple_haircut_pct"] == pytest.approx(0.25)
        assert res["explicit_growth_cap"] == pytest.approx(-0.05)
        assert len(res["reasons"]) == 2

    def test_loe_only_cliff_from_nested_guidance_container(self) -> None:
        pharma = SimpleNamespace(
            instrument_id="PHRM",
            symbol="PHRM",
            as_of="2026-12-16",
            periods=[
                {"report_period": "2022-12-31", "known_at": "2023-03-01", "revenue": 100.0},
                {"report_period": "2023-12-31", "known_at": "2024-03-01", "revenue": 106.0},
                {"report_period": "2024-12-31", "known_at": "2025-03-01", "revenue": 112.0},
                {"report_period": "2025-12-31", "known_at": "2026-03-01", "revenue": 119.0},
            ],
            forward_guidance={
                "guidance_next_fy_rev_growth": 0.05,
                "loe_5y_revenue_at_risk_pct": 0.22,
            },
        )
        res = evaluate_forward_cliff(pharma, decision_at="2026-12-16")
        assert res["forward_guidance_cliff"] is False
        assert res["loe_cliff_warning"] is True
        assert res["terminal_multiple_haircut_pct"] == pytest.approx(0.25)
        assert res["explicit_growth_cap"] == pytest.approx(0.02)

    def test_no_cliff_for_healthy_grower(self) -> None:
        steady = _make_fy_ledger(
            symbol="MSFT",
            name="Microsoft Corp.",
            yearly_rev_and_margin=[
                (2022, 198_270.0, 0.42),
                (2023, 211_915.0, 0.42),
                (2024, 245_122.0, 0.44),
                (2025, 278_000.0, 0.45),
            ],
        )
        steady.guidance_next_fy_rev_growth = 0.12  # type: ignore[attr-defined]
        steady.loe_5y_revenue_at_risk_pct = 0.0  # type: ignore[attr-defined]

        res = evaluate_forward_cliff(steady, decision_at="2026-12-16")
        assert res["forward_guidance_cliff"] is False
        assert res["loe_cliff_warning"] is False
        assert res["any_cliff_detected"] is False
        assert res["terminal_multiple_haircut_pct"] == pytest.approx(0.0)
        assert res["explicit_growth_cap"] is None
