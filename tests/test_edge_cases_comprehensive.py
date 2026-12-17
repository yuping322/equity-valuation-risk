"""Comprehensive adversarial & boundary test suite across IC ranker, QA, source authority, and quarterly drift."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from equity_valuation_risk.deep_research.ic_portfolio_ranker import (
    evaluate_case_for_ic,
    rank_ic_portfolio,
)
from equity_valuation_risk.deep_research.qa import (
    _check_valuation_and_thesis_consistency,
)
from equity_valuation_risk.deep_research.quarterly_drift import (
    QuarterlyPoint,
    detect_quarterly_drift,
)
from equity_valuation_risk.deep_research.source_authority import (
    SourceAuthorityTier,
    audit_case_sources,
    classify_source_url,
)


def _write_case(
    base: Path,
    symbol: str,
    *,
    current_price: Any = 100.0,
    target_price: Any = 150.0,
    conservative_target_price: Any = 135.0,
    upside: Any = 0.50,
    conservative_upside: Any = 0.35,
    valuation_aligned: bool = True,
    val_warnings: list[str] | None = None,
    rdcf_cagr: Any = -0.05,
    rdcf_base: Any = 0.08,
    ic_rec: str = "BUY",
    fqe_grade: str = "A",
    fqe_score: Any = 0.90,
    fqe_nested: bool = True,
    qa_critical: Any = 0,
    qa_warning: Any = 0,
    sq_det: bool = False,
    red_team_challenges: list[dict[str, Any]] | None = None,
) -> Path:
    cdir = base / f"case_{symbol}"
    for sub in ("financial_quality", "integrated", "normalized", "red_team"):
        (cdir / sub).mkdir(parents=True, exist_ok=True)

    (cdir / "valuation_v10_4_result.json").write_text(
        json.dumps(
            {
                "meta": {"symbol": symbol, "company": f"Co-{symbol}", "listing_market": "US"},
                "currency": "USD",
                "market_outputs": {
                    "current_price": current_price,
                    "target_price": target_price,
                    "conservative_target_price": conservative_target_price,
                    "upside": upside,
                    "conservative_upside": conservative_upside,
                    "valuation_aligned": valuation_aligned,
                },
                "reverse_dcf": {
                    "implied_revenue_cagr": rdcf_cagr,
                    "base_avg_revenue_growth": rdcf_base,
                },
                "issues": {"warnings": val_warnings or []},
            }
        ),
        encoding="utf-8",
    )
    (cdir / "subjective_thesis.json").write_text(
        json.dumps(
            {
                "symbol": symbol,
                "name": f"Co-{symbol}",
                "ic_recommendation": ic_rec,
                "key_risks": ["Risk 1", "Risk 2", "Risk 3"],
            }
        ),
        encoding="utf-8",
    )
    fqe_payload: dict[str, Any] = (
        {"verdict": {"grade": fqe_grade}, "scores": {"overall": fqe_score}}
        if fqe_nested
        else {"grade": fqe_grade, "overall_score": fqe_score}
    )
    (cdir / "financial_quality" / "verdict.json").write_text(
        json.dumps(fqe_payload), encoding="utf-8"
    )
    (cdir / "integrated" / "qa_report.json").write_text(
        json.dumps(
            {
                "qa_verdict": "Pass" if qa_critical == 0 and qa_warning == 0 else "Pass with Issues",
                "severity_counts": {"Critical": qa_critical, "Warning": qa_warning},
            }
        ),
        encoding="utf-8",
    )
    (cdir / "normalized" / "quarterly_drift.json").write_text(
        json.dumps({"has_high_severity_alert": sq_det}), encoding="utf-8"
    )
    if red_team_challenges is not None:
        (cdir / "red_team" / "memo.json").write_text(
            json.dumps({"challenges": red_team_challenges}), encoding="utf-8"
        )
    return cdir


# ---------------------------------------------------------------------------
# 1. IC Portfolio Ranker Boundary Tests
# ---------------------------------------------------------------------------


def test_ranker_empty_batch_and_missing_dir(tmp_path: Path) -> None:
    empty_res = rank_ic_portfolio([])
    assert empty_res == {"total_cases": 0, "tier_counts": {}, "ranked_candidates": []}

    missing = evaluate_case_for_ic(tmp_path / "does_not_exist")
    assert missing.decision_tier == "TIER_D_HOLD_AVOID"
    assert missing.current_price is None
    assert missing.entry_price_cap is None
    assert math.isfinite(missing.composite_score)


def test_ranker_corrupted_and_non_dict_json_does_not_crash(tmp_path: Path) -> None:
    cdir = tmp_path / "case_CORRUPT"
    for sub in ("financial_quality", "integrated", "normalized", "red_team"):
        (cdir / sub).mkdir(parents=True, exist_ok=True)
    (cdir / "valuation_v10_4_result.json").write_text("{broken json", encoding="utf-8")
    (cdir / "subjective_thesis.json").write_text("[1, 2, 3]", encoding="utf-8")
    (cdir / "financial_quality" / "verdict.json").write_bytes(b"\xff\xfe\x00\x01")
    (cdir / "integrated" / "qa_report.json").write_text("null", encoding="utf-8")
    (cdir / "red_team" / "memo.json").write_text('{"challenges": "not-a-list"}', encoding="utf-8")

    cand = evaluate_case_for_ic(cdir)
    assert cand.decision_tier == "TIER_D_HOLD_AVOID"
    assert math.isfinite(cand.composite_score)
    assert cand.critical_count == 0


def test_ranker_nan_inf_bool_and_bad_types_sanitized(tmp_path: Path) -> None:
    cdir = _write_case(
        tmp_path,
        "NANINF",
        current_price="nan",
        target_price="inf",
        conservative_target_price="-inf",
        upside=True,
        conservative_upside="not-a-number",
        fqe_score="nan",
        rdcf_cagr="inf",
        rdcf_base="-inf",
        qa_critical="bad-int",
        qa_warning=True,
    )
    cand = evaluate_case_for_ic(cdir)
    assert cand.current_price is None
    assert cand.target_price is None
    assert cand.conservative_target_price is None
    assert cand.upside is None
    assert cand.conservative_upside is None
    assert cand.fqe_score is None
    assert cand.rdcf_implied_cagr is None
    assert cand.rdcf_base_growth is None
    assert cand.critical_count == 0
    assert cand.warning_count == 0
    assert cand.entry_price_cap is None
    assert math.isfinite(cand.composite_score)


def test_ranker_explicit_zero_fqe_score_gets_zero_points_not_default_half(tmp_path: Path) -> None:
    zero_dir = _write_case(tmp_path, "ZERO", fqe_grade="B", fqe_score=0.0, ic_rec="BUY")
    missing_dir = _write_case(tmp_path, "MISS", fqe_grade="B", fqe_score=None, ic_rec="BUY")
    c_zero = evaluate_case_for_ic(zero_dir)
    c_miss = evaluate_case_for_ic(missing_dir)
    # Missing FQE defaults to 0.5 * 30 = 15.0 pts; explicit 0.0 must get 0.0 pts (15.0 pts lower)
    assert c_zero.fqe_score == 0.0
    assert c_miss.fqe_score is None
    assert round(c_miss.composite_score - c_zero.composite_score, 1) == 15.0


def test_ranker_fqe_scaling_flat_nested_and_clamping(tmp_path: Path) -> None:
    flat_88 = evaluate_case_for_ic(
        _write_case(tmp_path, "FLAT", fqe_grade="A", fqe_score=88.0, fqe_nested=False)
    )
    nested_88 = evaluate_case_for_ic(
        _write_case(tmp_path, "NEST", fqe_grade="A", fqe_score=0.88, fqe_nested=True)
    )
    assert flat_88.fqe_score == pytest.approx(0.88)
    assert flat_88.composite_score == nested_88.composite_score

    neg_fqe = evaluate_case_for_ic(
        _write_case(tmp_path, "NEG", fqe_grade="B", fqe_score=-20.0, fqe_nested=False)
    )
    over_fqe = evaluate_case_for_ic(
        _write_case(tmp_path, "OVER", fqe_grade="A", fqe_score=180.0, fqe_nested=False)
    )
    assert neg_fqe.fqe_score == 0.0
    assert over_fqe.fqe_score == 1.0


def test_ranker_zero_and_negative_prices_no_zero_division(tmp_path: Path) -> None:
    zero_tp = evaluate_case_for_ic(
        _write_case(
            tmp_path,
            "ZTP",
            current_price=10.0,
            target_price=0.0,
            conservative_target_price=0.0,
            upside=None,
            conservative_upside=None,
        )
    )
    assert zero_tp.conservative_upside == -1.0
    assert zero_tp.entry_price_cap is None

    neg_tp = evaluate_case_for_ic(
        _write_case(
            tmp_path,
            "NTP",
            current_price=0.0,
            target_price=-5.0,
            conservative_target_price=None,
            upside=None,
            conservative_upside=None,
        )
    )
    assert neg_tp.conservative_target_price is None
    assert neg_tp.conservative_upside is None
    assert neg_tp.entry_price_cap is None


@pytest.mark.parametrize(
    ("ic_rec", "qa_crit", "fqe_grade"),
    [
        ("SELL", 0, "A"),
        ("AVOID", 0, "A"),
        ("HOLD", 0, "A"),
        ("REDUCE", 0, "A"),
        ("BUY", 1, "A"),
        ("BUY", 0, "D"),
        ("BUY", 0, "F"),
    ],
)
def test_ranker_hard_vetoes_never_leak_into_watch_even_with_watch_flags(
    tmp_path: Path, ic_rec: str, qa_crit: int, fqe_grade: str
) -> None:
    """SELL/AVOID/HOLD, QA Critical, and FQE D/F must ALWAYS land in TIER_D_HOLD_AVOID."""
    cdir = _write_case(
        tmp_path,
        f"VETO_{ic_rec}_{qa_crit}_{fqe_grade}",
        ic_rec=ic_rec,
        qa_critical=qa_crit,
        fqe_grade=fqe_grade,
        sq_det=True,
        val_warnings=["TARGET_VS_HIST_ANCHOR_DIVERGENCE"],
        red_team_challenges=[{"severity": "critical", "resolved": False}],
    )
    cand = evaluate_case_for_ic(cdir)
    assert cand.decision_tier == "TIER_D_HOLD_AVOID"


def test_ranker_tier_threshold_boundaries_and_resolved_red_team(tmp_path: Path) -> None:
    # Resolved high red-team challenge does NOT block Tier-A
    tier_a = evaluate_case_for_ic(
        _write_case(
            tmp_path,
            "TIERA",
            conservative_upside=0.15,
            fqe_grade="A",
            fqe_score=0.95,
            rdcf_cagr=-0.10,
            rdcf_base=0.10,
            red_team_challenges=[{"severity": "high", "resolved": True}],
        )
    )
    assert tier_a.decision_tier == "TIER_A_CORE_BUY"

    # Just below 0.15 conservative upside -> drops to TIER_B_ACCUMULATE
    tier_b = evaluate_case_for_ic(
        _write_case(
            tmp_path,
            "TIERB",
            conservative_upside=0.149,
            fqe_grade="A",
            fqe_score=0.95,
            rdcf_cagr=-0.10,
            rdcf_base=0.10,
        )
    )
    assert tier_b.decision_tier == "TIER_B_ACCUMULATE"

    # Just below 0.10 conservative upside with no watch flags -> TIER_D_HOLD_AVOID
    tier_d = evaluate_case_for_ic(
        _write_case(
            tmp_path,
            "TIERD",
            conservative_upside=0.099,
            fqe_grade="A",
            fqe_score=0.95,
        )
    )
    assert tier_d.decision_tier == "TIER_D_HOLD_AVOID"


def test_ranker_deterministic_tie_breaking(tmp_path: Path) -> None:
    d_z = _write_case(tmp_path, "ZZZ")
    d_a = _write_case(tmp_path, "AAA")
    d_m = _write_case(tmp_path, "MMM")

    r1 = rank_ic_portfolio([d_z, d_a, d_m])
    r2 = rank_ic_portfolio([d_m, d_z, d_a])
    syms1 = [c["symbol"] for c in r1["ranked_candidates"]]
    syms2 = [c["symbol"] for c in r2["ranked_candidates"]]
    assert syms1 == ["AAA", "MMM", "ZZZ"]
    assert syms2 == syms1


# ---------------------------------------------------------------------------
# 2. Source Authority Boundary Tests
# ---------------------------------------------------------------------------


def test_source_authority_spoofing_case_ports_and_generic_portals() -> None:
    # Subdomain spoofing must NEVER be Tier-1
    spoof = classify_source_url("https://sec.gov.evil-aggregator.com/10k")
    assert spoof.tier != SourceAuthorityTier.TIER_1_PRIMARY

    # Uppercase + explicit port on real SEC domain -> still Tier-1
    legit = classify_source_url("https://WWW.SEC.GOV:443/Archives/edgar/data/12345/10k.htm")
    assert legit.tier == SourceAuthorityTier.TIER_1_PRIMARY

    # Malformed / empty URLs must not raise
    for bad in ("", "   ", "not-a-url", "ftp://example.com/file"):
        res = classify_source_url(bad)
        assert res.tier == SourceAuthorityTier.UNKNOWN

    # Generic portals (Eastmoney/Sina) must NOT satisfy Tier-1 primary requirement
    audit = audit_case_sources(
        [
            "https://data.eastmoney.com/report/123.html",
            "https://finance.sina.com.cn/stock/usstock/c/2026-12-16/doc.shtml",
        ],
        action_rating="BUY",
    )
    assert audit.tier_1_count == 0
    assert audit.meets_primary_threshold is False


# ---------------------------------------------------------------------------
# 3. Quarterly Drift Boundary Tests
# ---------------------------------------------------------------------------


def test_quarterly_drift_empty_exact_threshold_and_zero_base() -> None:
    empty = detect_quarterly_drift([])
    assert empty["coverage_status"] == "NO_QUARTERLY_DATA"
    assert empty["has_high_severity_alert"] is False

    # Loss/zero prior-year net income base -> must not divide by zero or falsely alert
    turnaround = [
        QuarterlyPoint(period_end="2025-09-30", revenue=100.0, net_income=0.0, gross_margin=0.25),
        QuarterlyPoint(period_end="2026-09-30", revenue=120.0, net_income=15.0, gross_margin=0.26),
    ]
    res_turn = detect_quarterly_drift(turnaround, ytd_net_income_yoy=0.30)
    assert res_turn["coverage_status"] == "OK"
    assert res_turn["has_high_severity_alert"] is False

    # Deceleration > 15pct gap: 2025Q3 NI=100 -> 2026Q3 NI=114 (+14% YoY vs YTD +30%, gap 16pct)
    decel = [
        QuarterlyPoint(period_end="2025-09-30", revenue=1000.0, net_income=100.0, gross_margin=0.25),
        QuarterlyPoint(period_end="2026-09-30", revenue=1100.0, net_income=114.0, gross_margin=0.25),
    ]
    res_decel = detect_quarterly_drift(decel, ytd_net_income_yoy=0.30, decel_gap_threshold=0.15)
    assert res_decel["has_high_severity_alert"] is True
    assert any(a["code"] == "SQ_PROFIT_DECEL_VS_YTD" for a in res_decel["alerts"])


def test_quarterly_drift_gross_margin_multi_year_trough() -> None:
    quarters = [
        QuarterlyPoint(period_end=f"2025-{m:02d}-28", revenue=100.0, net_income=10.0, gross_margin=0.25)
        for m in (3, 6, 9, 12)
    ] + [
        QuarterlyPoint(period_end="2026-03-31", revenue=100.0, net_income=10.0, gross_margin=0.24),
        QuarterlyPoint(period_end="2026-06-30", revenue=100.0, net_income=10.0, gross_margin=0.23),
        QuarterlyPoint(period_end="2026-09-30", revenue=100.0, net_income=10.0, gross_margin=0.19),
    ]
    res = detect_quarterly_drift(quarters)
    assert res["has_high_severity_alert"] is True
    assert any("MARGIN" in a["code"] for a in res["alerts"])


# ---------------------------------------------------------------------------
# 4. QA Prose & Alignment Boundary Tests
# ---------------------------------------------------------------------------


def test_qa_conservative_target_prose_exempt_while_stale_target_caught(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_QA"
    case_dir.mkdir()
    val = {
        "market_outputs": {
            "current_price": 200.0,
            "target_price": 406.48,
            "conservative_target_price": 355.38,
            "valuation_aligned": False,
        },
        "reverse_dcf": {"implied_revenue_cagr": 0.18, "base_avg_revenue_growth": 0.08},
        "issues": {"errors": [], "warnings": []},
    }
    # Mentioning 保守目标价 355.38 should NOT trigger stale target prose
    thesis_ok = {
        "ic_recommendation": "BUY",
        "conviction": "Medium",
        "core_thesis_summary": "基准目标价 406.48 元，压力情景保守目标价 355.38 元。",
    }
    issues_ok = _check_valuation_and_thesis_consistency(
        case_dir,
        valuation_result=val,
        valuation_loc="val.json",
        subjective_thesis=thesis_ok,
        thesis_loc="thesis.json",
        red_team_memo=None,
        red_team_loc="rt.json",
        quarterly_drift={"coverage_status": "NO_QUARTERLY_DATA", "alerts": []},
        drift_loc="drift.json",
    )
    descs_ok = [i.description for i in issues_ok]
    assert not any("THESIS_PROSE_STALE_TARGET" in d for d in descs_ok)
    assert any("VALUATION_RDCF_MISALIGNED" in d for d in descs_ok)
    assert any("NO_QUARTERLY_DATA" in d or "单季" in d for d in descs_ok)

    # Mentioning stale 模型目标价 54.06 AFTER valid 406.48 MUST still trigger THESIS_PROSE_STALE_TARGET
    thesis_stale = {
        "ic_recommendation": "BUY",
        "conviction": "Medium",
        "core_thesis_summary": "最新目标价 406.48 元，但旧版模型目标价 54.06 未删干净。",
    }
    issues_stale = _check_valuation_and_thesis_consistency(
        case_dir,
        valuation_result=val,
        valuation_loc="val.json",
        subjective_thesis=thesis_stale,
        thesis_loc="thesis.json",
        red_team_memo=None,
        red_team_loc="rt.json",
        quarterly_drift=None,
        drift_loc="drift.json",
    )
    assert any("THESIS_PROSE_STALE_TARGET" in i.description for i in issues_stale)
