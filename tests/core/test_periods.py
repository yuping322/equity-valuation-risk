"""Unit and regression tests for pure period conversion and PIT visibility engine."""

from __future__ import annotations

import pytest

from equity_valuation_risk.core.periods import (
    PeriodObservation,
    build_fy_normalization_window,
    compute_epv_from_window,
    derive_single_quarters,
    derive_ttm,
    parse_iso_utc,
    select_visible_revisions,
)


def _obs(
    obs_id: str,
    period_end: str,
    basis: str,
    value: float | None,
    *,
    known_at: str = "2026-04-30T23:59:59+08:00",
    revision: int = 1,
    scope: str = "consolidated",
    status: str = "reported",
) -> PeriodObservation:
    return PeriodObservation(
        observation_id=obs_id,
        instrument_id="CN:DEMO",
        metric="operating_profit",
        scope=scope,
        period_end=period_end,
        basis=basis,
        value=value,
        unit="CNY",
        status=status,
        known_at=known_at,
        revision=revision,
    )


def test_section_9_1_regression_fy_vs_four_ytd_periods() -> None:
    """Design doc §9.1: FY=100 and 4 YTD [25, 50, 75, 100] must yield identical NOPAT=75 and EPV=75/0.087/100."""
    fy_only = [_obs("fy-2025", "2025-12-31", "FY", 100.0)]
    four_ytd = [
        _obs("ytd-q1", "2025-03-31", "YTD", 25.0, known_at="2025-04-28T23:59:59+08:00"),
        _obs("ytd-h1", "2025-06-30", "YTD", 50.0, known_at="2025-08-25T23:59:59+08:00"),
        _obs("ytd-9m", "2025-09-30", "YTD", 75.0, known_at="2025-10-28T23:59:59+08:00"),
        _obs("ytd-12m", "2025-12-31", "YTD", 100.0, known_at="2026-04-25T23:59:59+08:00"),
    ]

    w_fy = build_fy_normalization_window(fy_only, "2026-05-01T00:00:00+08:00")
    w_ytd = build_fy_normalization_window(four_ytd, "2026-05-01T00:00:00+08:00")

    assert w_fy["normalized_average"] == pytest.approx(100.0)
    assert w_ytd["normalized_average"] == pytest.approx(100.0)

    epv_fy = compute_epv_from_window(w_fy["normalized_average"], 0.25, 0.087, 100.0, 0.0)
    epv_ytd = compute_epv_from_window(w_ytd["normalized_average"], 0.25, 0.087, 100.0, 0.0)

    expected_epv = 75.0 / 0.087 / 100.0
    assert epv_fy["nopat"] == pytest.approx(75.0)
    assert epv_ytd["nopat"] == pytest.approx(75.0)
    assert epv_fy["epv_per_share"] == pytest.approx(expected_epv)
    assert epv_ytd["epv_per_share"] == pytest.approx(expected_epv)


def test_ttm_bridge_and_missing_prior_h1() -> None:
    obs_complete = [
        _obs("fy24", "2024-12-31", "FY", 100.0),
        _obs("h1-24", "2024-06-30", "YTD", 40.0),
        _obs("h1-25", "2025-06-30", "YTD", 55.0),
    ]
    ttm = derive_ttm(obs_complete, "2025-06-30")
    assert ttm.value == pytest.approx(115.0)
    assert ttm.derivation_path == "path_a_ytd_bridge"

    obs_missing = [
        _obs("fy24", "2024-12-31", "FY", 100.0),
        _obs("h1-25", "2025-06-30", "YTD", 55.0),
    ]
    ttm_missing = derive_ttm(obs_missing, "2025-06-30")
    assert ttm_missing.value is None
    assert ttm_missing.status == "not_disclosed"


def test_pit_restatement_replay_and_naive_timestamp_rejection() -> None:
    v1 = _obs("h1-v1", "2025-06-30", "YTD", 50.0, known_at="2025-08-25T20:00:00+08:00", revision=1)
    v2 = _obs("h1-v2", "2025-06-30", "YTD", 42.0, known_at="2025-09-01T19:00:00+08:00", revision=2)

    assert select_visible_revisions([v1, v2], "2025-08-25T18:00:00+08:00") == []
    aug26 = select_visible_revisions([v1, v2], "2025-08-26T09:00:00+08:00")
    assert len(aug26) == 1 and aug26[0].value == 50.0 and aug26[0].revision == 1
    sep02 = select_visible_revisions([v1, v2], "2025-09-02T09:00:00+08:00")
    assert len(sep02) == 1 and sep02[0].value == 42.0 and sep02[0].revision == 2

    with pytest.raises(ValueError, match="Naive timestamp"):
        parse_iso_utc("2025-08-25T20:00:00")


def test_derive_single_quarters_and_scope_isolation() -> None:
    ytds = [
        _obs("q1", "2025-03-31", "YTD", 20.0),
        _obs("h1", "2025-06-30", "YTD", 55.0),
        _obs("h1-parent", "2025-06-30", "YTD", 999.0, scope="parent"),
    ]
    sqs = [s for s in derive_single_quarters(ytds) if s.scope == "consolidated"]
    by_pe = {s.period_end: s for s in sqs}
    assert by_pe["2025-03-31"].value == pytest.approx(20.0)
    assert by_pe["2025-06-30"].value == pytest.approx(35.0)
