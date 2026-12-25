"""Unit & integration tests for extracted V3 dual guardrails."""

from __future__ import annotations

from pathlib import Path

from equity_valuation_risk.core.gate import (
    DEEP_CYCLICAL_INDUSTRIES,
    V3_CYCLICAL_CORE_INDUSTRIES,
    check_cyclical_v3_guardrail,
    check_v3_stability_guardrail,
    evaluate_v3_dual_guardrail,
    is_deep_cyclical_industry,
)
from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
    screen_seven_tracks,
)
from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen


def test_v3_cyclical_core_industries_included_in_superset() -> None:
    assert len(V3_CYCLICAL_CORE_INDUSTRIES) == 15
    for ind in V3_CYCLICAL_CORE_INDUSTRIES:
        assert ind in DEEP_CYCLICAL_INDUSTRIES
        assert is_deep_cyclical_industry(ind) is True
    assert is_deep_cyclical_industry("食品饮料") is False
    assert is_deep_cyclical_industry("") is False
    assert is_deep_cyclical_industry(None) is False


def test_v3_cyclical_guardrail_rejects_peak_trap_negative_pb_and_nan() -> None:
    ok, note = check_cyclical_v3_guardrail("煤炭开采", pe_ttm=4.5, pb=1.5)
    assert ok is False and "景气高点陷阱" in note

    ok_pb, note_pb = check_cyclical_v3_guardrail("普钢", pe_ttm=10.0, pb=2.8)
    assert ok_pb is False and "PB=2.80>2.0" in note_pb

    ok_neg, note_neg = check_cyclical_v3_guardrail("水泥", pe_ttm=10.0, pb=-0.5)
    assert ok_neg is False and "PB<=0" in note_neg

    ok_pass, _ = check_cyclical_v3_guardrail("煤炭开采", pe_ttm=8.0, pb=1.2)
    assert ok_pass is True

    # Non-cyclical bypasses
    ok_non, _ = check_cyclical_v3_guardrail("白酒", pe_ttm=3.0, pb=8.0)
    assert ok_non is True

    # require_present fails closed on missing / NaN / bool
    ok_miss, _ = check_cyclical_v3_guardrail(
        "铜", pe_ttm=float("nan"), pb=True, require_present=True  # type: ignore[arg-type]
    )
    assert ok_miss is False


def test_v3_stability_guardrail_behavior_and_hostile_values() -> None:
    ok_none, _ = check_v3_stability_guardrail(None, None)
    assert ok_none is True

    ok_none_strict, _ = check_v3_stability_guardrail(None, None, missing_passes=False)
    assert ok_none_strict is False

    ok_good, _ = check_v3_stability_guardrail(12.5, 1.2)
    assert ok_good is True

    ok_low_roe, note_roe = check_v3_stability_guardrail(5.0, 1.0)
    assert ok_low_roe is False and "ROE=5.0%<8.0%" in note_roe

    ok_neg_ocf, note_ocf = check_v3_stability_guardrail(15.0, -0.3)
    assert ok_neg_ocf is False and "OCFPS=-0.30<=0" in note_ocf

    ok_hostile, _ = check_v3_stability_guardrail(float("inf"), True)  # type: ignore[arg-type]
    assert ok_hostile is False


def test_v3_dual_guardrail_wired_into_seven_track_and_weekly_screener(tmp_path: Path) -> None:
    res = evaluate_v3_dual_guardrail(
        "煤炭开采",
        pe_ttm=9.0,
        pb=1.3,
        prev_roe_ann_pct=14.0,
        prev_ocfps=2.1,
    )
    assert res.passed is True
    assert res.cyclical_pass is True
    assert res.stability_pass is True

    stable_cand = SevenTrackCandidateInput(
        ticker="600519.SH",
        name="稳健制造",
        industry="家用电器",
        mv_yi=200.0,
        evr_gate="PASS",
        pe_ttm=10.0,
        pb=1.5,
        dv_ttm_pct=4.5,
        dedt_profit=20.0,
        rev_yoy_pct=8.0,
        ocf=24.0,
        net_income=20.0,
        parent_equity=100.0,
        ocf_yield_pct=12.0,
        roic_pct=18.0,
        ocf_to_ni=1.2,
        dedt_yoy_pct=10.0,
        debt_ratio=0.30,
        prev_roe_ann_pct=15.0,
        prev_ocfps=1.8,
    )
    unstable_cand = SevenTrackCandidateInput(
        ticker="000002.SZ",
        name="单期脉冲",
        industry="家用电器",
        mv_yi=200.0,
        evr_gate="PASS",
        pe_ttm=9.5,
        pb=1.4,
        dv_ttm_pct=4.8,
        dedt_profit=20.0,
        rev_yoy_pct=8.0,
        ocf=23.0,
        net_income=20.0,
        parent_equity=100.0,
        ocf_yield_pct=12.5,
        roic_pct=17.0,
        ocf_to_ni=1.15,
        dedt_yoy_pct=10.0,
        debt_ratio=0.30,
        prev_roe_ann_pct=3.5,
        prev_ocfps=-0.5,
    )
    screened = screen_seven_tracks([stable_cand, unstable_cand])
    by_tk = {r["ticker"]: r for r in screened["all_matched"]}
    assert by_tk["600519.SH"]["v3_dual_guardrail_pass"] is True
    assert by_tk["000002.SZ"]["v3_stability_pass"] is False
    assert by_tk["000002.SZ"]["v3_dual_guardrail_pass"] is False

    # Seed prior snapshot so weekly_screener evaluates new entrants
    out_dir = tmp_path / "weekly"
    run_weekly_screen([stable_cand], out_dir=out_dir, snapshot_dir=out_dir, as_of="2026-12-15")
    pack = run_weekly_screen(
        [stable_cand, unstable_cand],
        out_dir=out_dir,
        snapshot_dir=out_dir,
        as_of="2026-12-22",
    )
    featured_tks = {r["ticker"] for r in pack["featured_new"]}
    assert "000002.SZ" not in featured_tks

    # Disabling enforce_v3_dual_guardrail allows it back as a featured new entrant
    out_relaxed = tmp_path / "weekly_relaxed"
    run_weekly_screen([stable_cand], out_dir=out_relaxed, snapshot_dir=out_relaxed, as_of="2026-12-15")
    pack_relaxed = run_weekly_screen(
        [stable_cand, unstable_cand],
        out_dir=out_relaxed,
        snapshot_dir=out_relaxed,
        as_of="2026-12-22",
        enforce_v3_dual_guardrail=False,
    )
    featured_relaxed = {r["ticker"] for r in pack_relaxed["featured_new"]}
    assert "000002.SZ" in featured_relaxed
