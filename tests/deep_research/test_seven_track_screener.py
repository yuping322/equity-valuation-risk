"""Unit and regression tests for the Seven-Track Subjective Fundamental Screener."""

from __future__ import annotations

import json
import math

from equity_valuation_risk.deep_research.seven_track_screener import (
    ALL_SEVEN_TRACKS,
    TRACK_A_DEEP_VALUE,
    TRACK_C2_GARP_GROWTH,
    TRACK_E_NET_CASH_FLOOR,
    TRACK_F_HIGH_RD_MOAT,
    TRACK_G_CASH_COW,
    TRACK_I_WC_KING,
    TRACK_J_FORTRESS_COMPOUNDER,
    SevenTrackCandidateInput,
    SevenTrackConfig,
    evaluate_evr_clean_base,
    format_seven_track_csv,
    format_seven_track_json,
    screen_seven_tracks,
)


def _clean_base(**overrides: object) -> SevenTrackCandidateInput:
    defaults: dict[str, object] = {
        "ticker": "600001.SH",
        "name": "测试龙头",
        "industry": "电气设备",
        "mv_yi": 120.0,
        "evr_gate": "PASS",
        "is_st": False,
        "pe_ttm": 12.0,
        "pb": 1.5,
        "ps_ttm": 2.0,
        "dv_ttm_pct": 1.0,
        "rev_yoy_pct": 5.0,
        "dedt_profit": 5e8,
        "dedt_yoy_pct": 10.0,
        "ocf": 6e8,
        "net_income": 5e8,
        "ocf_yield_pct": 5.0,
        "ocf_to_ni": 1.2,
        "gross_margin_pct": 30.0,
        "gross_margin_chg_pp": 0.5,
        "roic_pct": 10.0,
        "prev_roic_pct": 9.5,
        "ar_yoy_pct": 8.0,
        "ar_to_rev": 0.25,
        "goodwill_to_equity": 0.05,
        "debt_ratio": 0.40,
        "parent_equity": 5e9,
        "net_cash": 1e9,
        "net_cash_to_mv": 0.08,
        "rd_ratio_pct": 4.0,
    }
    defaults.update(overrides)
    return SevenTrackCandidateInput(**defaults)  # type: ignore[arg-type]


def test_evr_clean_base_rejects_st_veto_and_forensic_flags() -> None:
    cfg = SevenTrackConfig()
    ok, reasons = evaluate_evr_clean_base(_clean_base(), cfg)
    assert ok is True
    assert reasons == []

    bad = _clean_base(
        name="*ST测试",
        evr_gate="VETO",
        goodwill_to_equity=0.50,
        debt_ratio=0.88,
        ocf=-1e7,
        gross_margin_chg_pp=-5.0,
        ar_yoy_pct=60.0,
        rev_yoy_pct=10.0,
    )
    ok_bad, bad_reasons = evaluate_evr_clean_base(bad, cfg)
    assert ok_bad is False
    assert "ST_OR_DELISTING_RISK" in bad_reasons
    assert "EVR_GATE_VETO" in bad_reasons
    assert "HIGH_GOODWILL_OVERHANG" in bad_reasons
    assert "HIGH_LEVERAGE" in bad_reasons
    assert "NON_POSITIVE_OCF" in bad_reasons
    assert "GROSS_MARGIN_COLLAPSE" in bad_reasons
    assert "AR_OUTPACING_REVENUE" in bad_reasons


def test_track_a_deep_value_and_special_dividend_cap() -> None:
    good_a = _clean_base(ticker="600100.SH", dv_ttm_pct=5.5, pe_ttm=10.0, pb=1.2)
    outlier_div = _clean_base(ticker="600101.SH", dv_ttm_pct=22.0, pe_ttm=10.0, pb=1.2)
    res = screen_seven_tracks([good_a, outlier_div])
    hits_a = [r["ticker"] for r in res["per_track_top"][TRACK_A_DEEP_VALUE]]
    assert hits_a == ["600100.SH"]


def test_track_g_high_ocf_yield() -> None:
    cow = _clean_base(
        ticker="600200.SH", ocf_yield_pct=18.0, ocf_to_ni=1.4, rev_yoy_pct=8.0, pe_ttm=14.0
    )
    weak_conv = _clean_base(
        ticker="600201.SH", ocf_yield_pct=18.0, ocf_to_ni=0.8, rev_yoy_pct=8.0, pe_ttm=14.0
    )
    res = screen_seven_tracks([cow, weak_conv])
    assert [r["ticker"] for r in res["per_track_top"][TRACK_G_CASH_COW]] == ["600200.SH"]


def test_track_e_strict_net_cash_floor_rejects_negative_net_cash() -> None:
    strict_ok = _clean_base(
        ticker="600894.SH",
        pb=0.73,
        net_cash_to_mv=0.54,
        dv_ttm_pct=6.6,
        goodwill_to_equity=0.02,
        debt_ratio=0.35,
    )
    neg_nc = _clean_base(
        ticker="600971.SH",
        pb=0.67,
        net_cash_to_mv=-0.02,
        dv_ttm_pct=3.7,
        goodwill_to_equity=0.01,
        debt_ratio=0.45,
    )
    res = screen_seven_tracks([strict_ok, neg_nc])
    assert [r["ticker"] for r in res["per_track_top"][TRACK_E_NET_CASH_FLOOR]] == ["600894.SH"]


def test_track_i_and_track_j_moat_and_fortress_compounder() -> None:
    moat = _clean_base(
        ticker="603444.SH",
        ar_to_rev=0.05,
        contract_liab_to_rev=0.18,
        ocf_to_ni=1.2,
        net_cash=2e9,
        roic_pct=22.0,
        prev_roic_pct=20.0,
        debt_ratio=0.25,
        rev_yoy_pct=18.0,
        pe_ttm=15.0,
    )
    res = screen_seven_tracks([moat])
    assert [r["ticker"] for r in res["per_track_top"][TRACK_I_WC_KING]] == ["603444.SH"]
    assert [r["ticker"] for r in res["per_track_top"][TRACK_J_FORTRESS_COMPOUNDER]] == ["603444.SH"]


def test_track_c2_no_hard_contract_liab_gate_but_bonus_applies() -> None:
    no_cl = _clean_base(
        ticker="300001.SZ",
        rev_yoy_pct=35.0,
        dedt_yoy_pct=50.0,
        pe_ttm=25.0,
        contract_liab_yoy_pct=None,
    )
    with_cl = _clean_base(
        ticker="300002.SZ",
        rev_yoy_pct=35.0,
        dedt_yoy_pct=50.0,
        pe_ttm=25.0,
        contract_liab_yoy_pct=80.0,
    )
    res = screen_seven_tracks([no_cl, with_cl])
    top_c2 = res["per_track_top"][TRACK_C2_GARP_GROWTH]
    assert [r["ticker"] for r in top_c2] == ["300002.SZ", "300001.SZ"]
    assert top_c2[0]["track_scores"][TRACK_C2_GARP_GROWTH] > top_c2[1]["track_scores"][TRACK_C2_GARP_GROWTH]


def test_track_f_high_rd_moat_allows_unprofitable_innovator() -> None:
    biotech = _clean_base(
        ticker="688428.SH",
        industry="生物制药",
        dedt_profit=-1e8,
        ocf=-5e7,
        pe_ttm=-20.0,
        ps_ttm=11.0,
        rd_ratio_pct=35.0,
        gross_margin_pct=88.0,
        gross_margin_chg_pp=1.0,
        rev_yoy_pct=65.0,
        net_cash=3e9,
        debt_ratio=0.25,
        goodwill_to_equity=0.0,
    )
    res = screen_seven_tracks([biotech])
    assert [r["ticker"] for r in res["per_track_top"][TRACK_F_HIGH_RD_MOAT]] == ["688428.SH"]
    # Unprofitable biotech should NOT leak into Track A or Track C2
    assert res["per_track_top"][TRACK_A_DEEP_VALUE] == []
    assert res["per_track_top"][TRACK_C2_GARP_GROWTH] == []


def test_multi_track_resonance_scope_filters_and_rfc8259_export() -> None:
    star = _clean_base(
        ticker="603444.SH",
        name="吉比特",
        industry="互联网",
        mv_yi=235.0,
        pe_ttm=10.9,
        pb=4.04,
        ps_ttm=4.5,
        dv_ttm_pct=7.0,
        rev_yoy_pct=23.0,
        dedt_yoy_pct=29.0,
        ocf_yield_pct=12.0,
        ocf_to_ni=1.3,
        gross_margin_pct=85.0,
        roic_pct=27.0,
        prev_roic_pct=24.0,
        ar_to_rev=0.05,
        contract_liab_to_rev=0.15,
        debt_ratio=0.22,
        net_cash=3e9,
        rd_ratio_pct=18.0,
    )
    nan_stock = _clean_base(
        ticker="000999.SZ",
        industry="互联网",
        mv_yi=50.0,
        pe_ttm=math.nan,
        dv_ttm_pct=math.inf,
    )
    filtered_out = _clean_base(ticker="601000.SH", industry="煤炭开采", mv_yi=500.0, dv_ttm_pct=6.0)

    cfg = SevenTrackConfig(allowed_industries=("互联网",), min_mv_yi=100.0, max_mv_yi=300.0)
    res = screen_seven_tracks([star, nan_stock, filtered_out], config=cfg)

    assert len(ALL_SEVEN_TRACKS) == 7
    assert res["summary"]["scope_filtered_out"] == 2
    assert res["summary"]["strong_resonance_count"] == 1
    assert res["strong_resonance"][0]["ticker"] == "603444.SH"
    assert res["strong_resonance"][0]["n_tracks"] == 5

    raw_json = format_seven_track_json(res)
    parsed = json.loads(raw_json)
    assert parsed["schema_version"] == "evr.seven_track_screener.v1"

    csv_text = format_seven_track_csv(res)
    assert "603444.SH" in csv_text
    assert "n_tracks,tracks_hit" in csv_text
