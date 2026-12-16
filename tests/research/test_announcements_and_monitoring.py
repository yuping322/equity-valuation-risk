"""Unit tests for Lixinger announcements adapter and Thesis monitoring state machine."""

from __future__ import annotations

from typing import Any

from equity_valuation_risk.providers.lixinger_announcements import (
    LixingerAnnouncementClient,
    ResearchEventType,
    deduplicate_events,
    map_lixinger_announcement_types,
)
from equity_valuation_risk.research.monitoring import (
    IndicatorObservation,
    ObservationOutcome,
    ThesisIndicator,
    evaluate_thesis_indicator,
)


def _mock_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "date": "2026-04-20",
            "linkText": "2025年年度报告",
            "linkUrl": "https://static.cninfo.com.cn/2025_ar.pdf",
            "types": ["fs"],
        },
        {
            "date": "2026-04-20",
            "linkText": "2025年年度报告",
            "linkUrl": "https://static.cninfo.com.cn/2025_ar.pdf",
            "types": ["fs"],
        },
        {
            "date": "2026-01-15",
            "linkText": "2025年度业绩预告",
            "linkUrl": "https://static.cninfo.com.cn/2025_fc.pdf",
            "types": ["fsfc"],
        },
    ]


def test_announcement_mapping_and_idempotent_dedupe() -> None:
    assert map_lixinger_announcement_types(["fs"]) is ResearchEventType.PERIODIC_REPORT
    assert map_lixinger_announcement_types(["fsfc"]) is ResearchEventType.EARNINGS_PREANNOUNCEMENT
    assert map_lixinger_announcement_types(["o_d"]) is ResearchEventType.OPERATING_DATA_RELEASE
    assert map_lixinger_announcement_types(["i_l"]) is ResearchEventType.INQUIRY_OR_RISK_NOTICE
    assert map_lixinger_announcement_types(["srp"]) is ResearchEventType.CAPITAL_ACTION

    client = LixingerAnnouncementClient(post_fn=_mock_post)
    events = client.fetch_announcements("300750", "2026-01-01", "2026-04-21T10:00:00+08:00")
    deduped = deduplicate_events(events)
    assert len(events) == 3
    assert len(deduped) == 2
    assert deduped[0].event_type is ResearchEventType.PERIODIC_REPORT
    assert deduped[1].event_type is ResearchEventType.EARNINGS_PREANNOUNCEMENT


def test_section_5_5_thesis_capex_fy_vs_h1_state_machine() -> None:
    """Design doc §5.5: CapEx/Revenue <= 8% for 2 consecutive FYs; H1 must NOT count as 2nd FY."""
    indicator = ThesisIndicator(
        indicator_id="capex_discipline",
        metric="capex_to_revenue",
        period_basis="FY",
        operator="<=",
        threshold=0.08,
        consecutive_periods_required=2,
    )

    # Year 1 = 13% + H1 = 14% -> H1 ignored, only 1 FY deviation -> DEVIATED_ONCE
    res1 = evaluate_thesis_indicator(
        indicator,
        [
            IndicatorObservation("2025-12-31", "FY", 0.13),
            IndicatorObservation("2026-06-30", "YTD", 0.14),
        ],
    )
    assert res1.outcome is ObservationOutcome.DEVIATED_ONCE
    assert res1.consecutive_deviations == 1
    assert res1.ignored_mismatched_periods == ("2026-06-30:YTD",)
    assert res1.human_status == "pending_review"

    # Year 2 = 12% -> 2 consecutive FY deviations -> FORCED_REVIEW
    res2 = evaluate_thesis_indicator(
        indicator,
        [
            IndicatorObservation("2025-12-31", "FY", 0.13),
            IndicatorObservation("2026-06-30", "YTD", 0.14),
            IndicatorObservation("2026-12-31", "FY", 0.12),
        ],
    )
    assert res2.outcome is ObservationOutcome.FORCED_REVIEW
    assert res2.consecutive_deviations == 2

    # Missing latest FY -> INSUFFICIENT_EVIDENCE
    res_missing = evaluate_thesis_indicator(
        indicator,
        [IndicatorObservation("2025-12-31", "FY", None, status="not_disclosed")],
    )
    assert res_missing.outcome is ObservationOutcome.INSUFFICIENT_EVIDENCE
