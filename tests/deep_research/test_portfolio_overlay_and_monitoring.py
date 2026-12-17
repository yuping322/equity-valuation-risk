"""Unit tests for P3.1 portfolio decorrelation overlay and thesis monitoring lifecycle."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from equity_valuation_risk.deep_research.portfolio_overlay import (
    MACRO_AI_SEMI_CAPEX,
    MACRO_CN_RATES_SOE,
    MACRO_GEOPOLITICS_TARIFF,
    MACRO_GLOBAL_CONSUMER,
    MACRO_INDUSTRIAL_METALS,
    MACRO_LONG_DURATION_GROWTH,
    MACRO_OIL_GAS,
    MACRO_RISK_BUCKETS,
    MACRO_US_RATES_FIN,
    compute_composite_score,
    construct_decorrelated_portfolio,
    infer_macro_buckets,
    pearson_correlation,
)
from equity_valuation_risk.research.monitoring import (
    CatalystCheckpoint,
    CatalystStatus,
    IndicatorObservation,
    ObservationOutcome,
    ThesisIndicator,
    ThesisLifecycleState,
    ThesisRecord,
    load_thesis_ledger,
    review_thesis_state,
    save_thesis_ledger,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_infer_macro_buckets_deterministic_across_8_buckets() -> None:
    assert len(MACRO_RISK_BUCKETS) == 8
    assert infer_macro_buckets("Integrated Oil & Gas", "US") == [MACRO_OIL_GAS]
    assert infer_macro_buckets("石油石化", "CN") == [MACRO_OIL_GAS]
    assert infer_macro_buckets("Copper Mining", "HK") == [MACRO_INDUSTRIAL_METALS]
    assert infer_macro_buckets("Commercial Banks", "CN", tags=["央企"]) == [MACRO_CN_RATES_SOE]
    assert infer_macro_buckets("Regional Banks", "US") == [MACRO_US_RATES_FIN]
    assert infer_macro_buckets("Semiconductor Foundry", "US", tags=["AI"]) == [
        MACRO_AI_SEMI_CAPEX
    ]
    assert infer_macro_buckets("Consumer Staples", "US") == [MACRO_GLOBAL_CONSUMER]
    assert infer_macro_buckets("Container Shipping", "HK", tags=["export", "tariff"]) == [
        MACRO_GEOPOLITICS_TARIFF
    ]
    assert infer_macro_buckets("Biotechnology", "US", tags=["SaaS"]) == [
        MACRO_LONG_DURATION_GROWTH
    ]
    # Multi-bucket deterministic canonical order
    multi = infer_macro_buckets("Semiconductor", "CN", tags=["export", "tariff"])
    assert multi == [MACRO_AI_SEMI_CAPEX, MACRO_GEOPOLITICS_TARIFF]
    assert infer_macro_buckets("", "") == []


def test_composite_score_and_pearson_correlation() -> None:
    score = compute_composite_score(
        {"conviction": 80.0, "fqe": 90.0, "upside_capped": 40.0, "moat": 60.0}
    )
    assert score == pytest.approx(0.35 * 80 + 0.25 * 90 + 0.25 * 40 + 0.15 * 60)

    assert pearson_correlation([1.0, 2.0, 3.0, 4.0], [2.0, 4.0, 6.0, 8.0]) == pytest.approx(1.0)
    assert pearson_correlation([1.0, 2.0, 3.0, 4.0], [8.0, 6.0, 4.0, 2.0]) == pytest.approx(-1.0)
    assert pearson_correlation([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
    assert pearson_correlation([1.0, float("nan"), 2.0, 3.0], [2.0, 5.0, 4.0, 6.0]) == pytest.approx(
        1.0
    )


def test_construct_decorrelated_portfolio_fixes_7_oil_stock_crowding_and_reports_tracks() -> None:
    candidates = []
    # 7 oil & gas stocks with top scores — must be capped at 5 of 20 (25%)
    for i in range(7):
        candidates.append(
            {
                "ticker": f"OIL{i + 1}",
                "industry": "Oil & Gas Upstream",
                "market": "US",
                "track": "A" if i < 4 else "B",
                "conviction": 95 - i,
                "fqe": 90 - i,
                "upside_capped": 50 - i,
                "moat": 80 - i,
            }
        )

    # 18 diversified non-oil candidates across other buckets and tracks A/B/C
    diversified_specs = [
        ("SEMI1", "Semiconductors", "US", "A"),
        ("SEMI2", "Semiconductors", "US", "A"),
        ("SEMI3", "AI Datacenter", "US", "B"),
        ("BANK1", "Commercial Banks", "US", "B"),
        ("BANK2", "Insurance", "US", "B"),
        ("SOE1", "Electric Utilities", "CN", "C"),
        ("SOE2", "Telecom", "HK", "C"),
        ("SOE3", "Commercial Banks", "CN", "C"),
        ("MET1", "Copper Mining", "HK", "B"),
        ("MET2", "Gold Mining", "US", "B"),
        ("CONS1", "Consumer Staples", "US", "A"),
        ("CONS2", "Luxury Retail", "HK", "A"),
        ("CONS3", "Beverage", "CN", "C"),
        ("GEO1", "Aerospace & Defense", "US", "B"),
        ("GEO2", "Container Shipping", "HK", "C"),
        ("GRO1", "Biotechnology", "US", "A"),
        ("GRO2", "Enterprise Software", "US", "A"),
        ("GRO3", "Clean Energy Solar", "CN", "B"),
    ]
    for idx, (ticker, ind, mkt, track) in enumerate(diversified_specs):
        candidates.append(
            {
                "ticker": ticker,
                "industry": ind,
                "market": mkt,
                "track": track,
                "conviction": 82 - idx * 0.5,
                "fqe": 80 - idx * 0.5,
                "upside_capped": 40 - idx * 0.5,
                "moat": 75 - idx * 0.5,
            }
        )

    result = construct_decorrelated_portfolio(
        candidates,
        target_n=20,
        max_bucket_share=0.25,
    )

    assert result["summary"]["selected_count"] == 20
    assert result["summary"]["all_buckets_within_budget"] is True

    oil_exposure = result["bucket_exposure"][MACRO_OIL_GAS]
    assert oil_exposure["count"] == 5
    assert oil_exposure["share_of_target"] == pytest.approx(0.25)
    assert oil_exposure["within_budget"] is True
    assert oil_exposure["tickers"] == ["OIL1", "OIL2", "OIL3", "OIL4", "OIL5"]

    oil_benched = [
        b
        for b in result["bench_substitutes"]
        if b["reason_code"] == "MACRO_BUCKET_CAP_EXCEEDED"
    ]
    assert [b["ticker"] for b in oil_benched] == ["OIL6", "OIL7"]
    assert all(MACRO_OIL_GAS in b["breached_buckets"] for b in oil_benched)

    # Track A/B/C distribution sums to selected_count
    track_dist = result["track_distribution"]
    assert track_dist["A"]["count"] + track_dist["B"]["count"] + track_dist["C"]["count"] == 20
    assert track_dist["A"]["count"] > 0
    assert track_dist["B"]["count"] > 0
    assert track_dist["C"]["count"] > 0

    # Strict RFC-8259 JSON serializability
    encoded = json.dumps(result, allow_nan=False)
    assert "OIL6" in encoded


def test_construct_decorrelated_portfolio_correlation_clustering_prunes_excess_members() -> None:
    base_ret = [0.01, -0.02, 0.03, 0.015, -0.01, 0.025, -0.005, 0.02]
    orth_ret = [-0.02, 0.01, 0.005, -0.015, 0.03, -0.01, 0.025, -0.005]

    candidates = [
        {
            "ticker": "CHIP_A",
            "industry": "Semiconductors",
            "market": "US",
            "track": "A",
            "conviction": 92,
            "fqe": 90,
            "upside_capped": 45,
            "moat": 88,
        },
        {
            "ticker": "CHIP_B",
            "industry": "Semiconductors",
            "market": "US",
            "track": "A",
            "conviction": 86,
            "fqe": 85,
            "upside_capped": 40,
            "moat": 80,
        },
        {
            "ticker": "CHIP_C",
            "industry": "Semiconductors",
            "market": "US",
            "track": "B",
            "conviction": 78,
            "fqe": 75,
            "upside_capped": 35,
            "moat": 70,
        },
        {
            "ticker": "CHIP_D",
            "industry": "Semiconductors",
            "market": "US",
            "track": "B",
            "conviction": 70,
            "fqe": 70,
            "upside_capped": 30,
            "moat": 65,
        },
        {
            "ticker": "CONS_X",
            "industry": "Consumer Staples",
            "market": "US",
            "track": "C",
            "conviction": 68,
            "fqe": 72,
            "upside_capped": 28,
            "moat": 75,
        },
    ]

    returns_matrix = {
        "CHIP_A": base_ret,
        "CHIP_B": [x * 1.05 + 0.001 for x in base_ret],
        "CHIP_C": [x * 0.95 - 0.0005 for x in base_ret],
        "CHIP_D": [x * 1.10 + 0.0002 for x in base_ret],
        "CONS_X": orth_ret,
    }

    result = construct_decorrelated_portfolio(
        candidates,
        returns_matrix=returns_matrix,
        target_n=4,
        max_bucket_share=0.50,
        corr_threshold=0.75,
        max_per_cluster=2,
    )

    selected_tickers = [s["ticker"] for s in result["selected"]]
    assert selected_tickers == ["CHIP_A", "CHIP_B", "CONS_X"]
    assert result["summary"]["cluster_pruned_count"] == 2

    pruned = [
        b
        for b in result["bench_substitutes"]
        if b["reason_code"] == "CORRELATION_CLUSTER_PRUNED"
    ]
    assert [b["ticker"] for b in pruned] == ["CHIP_C", "CHIP_D"]
    assert all("CORR_CLUSTER_01" in b["reason"] for b in pruned)
    assert all(b["kept_leaders"] == ["CHIP_A", "CHIP_B"] for b in pruned)
    assert all(b["max_corr_with_kept"] > 0.75 for b in pruned)


def test_construct_decorrelated_portfolio_validates_parameters() -> None:
    with pytest.raises(ValueError, match="target_n"):
        construct_decorrelated_portfolio([], target_n=0)
    with pytest.raises(ValueError, match="max_bucket_share"):
        construct_decorrelated_portfolio([], max_bucket_share=0.0)
    with pytest.raises(ValueError, match="corr_threshold"):
        construct_decorrelated_portfolio([], corr_threshold=1.5)
    with pytest.raises(ValueError, match="max_per_cluster"):
        construct_decorrelated_portfolio([], max_per_cluster=0)


def _sample_thesis_record() -> ThesisRecord:
    return ThesisRecord(
        thesis_id="THESIS-300750-2026",
        instrument_id="300750.SZ",
        claim="ROIC stays >= 15% while CapEx/Revenue stays <= 8%",
        owner="pm_team",
        expires_at="2028-12-31",
        version=1,
        indicators=(
            ThesisIndicator(
                indicator_id="roic_floor",
                metric="roic",
                period_basis="FY",
                operator=">=",
                threshold=0.15,
                consecutive_periods_required=2,
                warning_threshold=0.17,
                upper_bound=0.22,
                is_hard_falsifier=True,
            ),
        ),
        catalysts=(
            CatalystCheckpoint(
                catalyst_id="cat_eu_plant",
                description="Hungary battery plant reaches commercial SOP",
                expected_by="2026-09-30",
                status=CatalystStatus.PENDING,
            ),
        ),
    )


def test_thesis_lifecycle_4_state_transitions_and_append_only_history() -> None:
    record = _sample_thesis_record()

    # 1. ON_TRACK: passes threshold & warning, below upper_bound, catalyst not yet expired
    r1 = review_thesis_state(
        record,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.19)]},
        as_of_date="2026-06-30",
    )
    assert r1["new_state"] == ThesisLifecycleState.ON_TRACK.value
    assert r1["lifecycle_state"] is ThesisLifecycleState.ON_TRACK
    assert len(r1["review_history"]) == 1

    # 2. STRENGTHENED: beats upper_bound (0.24 >= 0.22)
    r2 = review_thesis_state(
        r1["updated_record"],
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.24)]},
        as_of_date="2026-07-15",
    )
    assert r2["new_state"] == ThesisLifecycleState.STRENGTHENED.value
    assert "beat_upper_bound:roic_floor" in r2["triggers"]
    assert len(r2["review_history"]) == 2
    assert r2["review_history"][0]["new_state"] == "ON_TRACK"
    assert r2["review_history"][1]["previous_state"] == "ON_TRACK"

    # 3. NEEDS_INVESTIGATION: warning breach (0.16 < warning 0.17, though >= threshold 0.15)
    r3 = review_thesis_state(
        r2["updated_record"],
        {"roic_floor": [IndicatorObservation("2026-12-31", "FY", 0.16)]},
        as_of_date="2026-08-15",
    )
    assert r3["new_state"] == ThesisLifecycleState.NEEDS_INVESTIGATION.value
    assert "warning_breach:roic_floor" in r3["triggers"]
    assert len(r3["review_history"]) == 3

    # 4. NEEDS_INVESTIGATION via quarterly_drift_high_count > 0
    r4 = review_thesis_state(
        record,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.19)]},
        quarterly_drift_high_count=2,
        as_of_date="2026-06-30",
    )
    assert r4["new_state"] == ThesisLifecycleState.NEEDS_INVESTIGATION.value
    assert "quarterly_drift_high_count=2" in r4["triggers"]

    # 5. NEEDS_INVESTIGATION via expired catalyst (as_of_date > expected_by)
    r5 = review_thesis_state(
        record,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.19)]},
        as_of_date="2026-12-16",
    )
    assert r5["new_state"] == ThesisLifecycleState.NEEDS_INVESTIGATION.value
    assert r5["expired_catalysts"] == ["cat_eu_plant"]
    assert r5["updated_record"].catalysts[0].status is CatalystStatus.EXPIRED

    # 6. FALSIFIED_DOWNGRADE via hard falsifier (2 consecutive FY breaches)
    r6 = review_thesis_state(
        r3["updated_record"],
        {
            "roic_floor": [
                IndicatorObservation("2025-12-31", "FY", 0.12),
                IndicatorObservation("2026-12-31", "FY", 0.11),
            ]
        },
        as_of_date="2026-12-16",
    )
    assert r6["new_state"] == ThesisLifecycleState.FALSIFIED_DOWNGRADE.value
    assert "hard_indicator_falsified:roic_floor" in r6["triggers"]
    assert r6["indicator_results"][0]["outcome"] == ObservationOutcome.FORCED_REVIEW.value
    assert len(r6["review_history"]) == 4

    # 7. FALSIFIED_DOWNGRADE via kill_switch_action="VETO" overrides materialized catalyst
    record_with_mat = ThesisRecord(
        thesis_id=record.thesis_id,
        instrument_id=record.instrument_id,
        claim=record.claim,
        owner=record.owner,
        expires_at=record.expires_at,
        indicators=record.indicators,
        catalysts=(
            CatalystCheckpoint(
                catalyst_id="cat_eu_plant",
                description="Hungary SOP",
                expected_by="2026-09-30",
                status=CatalystStatus.MATERIALIZED,
                observed_date="2026-09-15",
                evidence="Official filing",
            ),
        ),
    )
    r_mat = review_thesis_state(
        record_with_mat,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.19)]},
        as_of_date="2026-12-16",
    )
    assert r_mat["new_state"] == ThesisLifecycleState.STRENGTHENED.value
    assert r_mat["materialized_catalysts"] == ["cat_eu_plant"]

    r_veto = review_thesis_state(
        record_with_mat,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.25)]},
        kill_switch_action="VETO",
        as_of_date="2026-12-16",
    )
    assert r_veto["new_state"] == ThesisLifecycleState.FALSIFIED_DOWNGRADE.value
    assert "kill_switch_action=VETO" in r_veto["triggers"]


def test_save_and_load_thesis_ledger_rfc8259_roundtrip(tmp_path: Path) -> None:
    record = _sample_thesis_record()
    reviewed = review_thesis_state(
        record,
        {"roic_floor": [IndicatorObservation("2025-12-31", "FY", 0.24)]},
        as_of_date="2026-07-15",
    )["updated_record"]

    ledger_path = save_thesis_ledger(tmp_path, reviewed)
    assert ledger_path == tmp_path / "integrated" / "thesis_ledger.json"
    assert ledger_path.exists()

    loaded = load_thesis_ledger(tmp_path)
    assert loaded == reviewed
    assert loaded.lifecycle_state is ThesisLifecycleState.STRENGTHENED
    assert len(loaded.review_history) == 1
    assert loaded.catalysts[0].status is CatalystStatus.PENDING

    # RFC-8259 allow_nan=False rejects NaN values
    bad_record = ThesisRecord(
        thesis_id="BAD",
        instrument_id="BAD",
        claim="invalid nan",
        owner="qa",
        expires_at="2027-01-01",
        indicators=(
            ThesisIndicator(
                indicator_id="nan_ind",
                metric="roic",
                period_basis="FY",
                operator=">=",
                threshold=math.nan,
            ),
        ),
    )
    with pytest.raises(ValueError):
        save_thesis_ledger(tmp_path, bad_record)


def test_monitoring_checklist_schema_backward_compatible() -> None:
    schema = json.loads(
        (REPO_ROOT / "contracts/schemas/monitoring_checklist.schema.json").read_text(
            encoding="utf-8"
        )
    )
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    # Legacy payload (no lifecycle_state / catalysts / review_history) remains valid
    legacy_payload = {
        "checklist_id": "chk-001",
        "instrument_id": "300750.SZ",
        "thesis_id": "THESIS-001",
        "as_of_date": "2026-12-16",
        "review_date": "2026-12-16",
        "review_frequency": "QUARTERLY",
        "indicators": [
            {
                "indicator_id": "capex_discipline",
                "metric": "capex_to_revenue",
                "period_basis": "FY",
                "operator": "<=",
                "threshold": 0.08,
                "consecutive_periods_required": 2,
                "status": "pass",
            }
        ],
    }
    validator.validate(legacy_payload)

    # Extended payload with lifecycle_state, catalysts, review_history, and bounds is valid
    extended_payload = {
        **legacy_payload,
        "lifecycle_state": "STRENGTHENED",
        "catalysts": [
            {
                "catalyst_id": "cat_1",
                "description": "SOP reached",
                "expected_by": "2026-09-30",
                "status": "MATERIALIZED",
                "observed_date": "2026-09-20",
                "evidence": "Filing",
            }
        ],
        "review_history": [
            {
                "review_index": 1,
                "as_of_date": "2026-12-16",
                "previous_state": "ON_TRACK",
                "new_state": "STRENGTHENED",
                "kill_switch_action": "PASS",
                "quarterly_drift_high_count": 0,
                "triggers": ["materialized_catalyst:cat_1"],
            }
        ],
        "indicators": [
            {
                **legacy_payload["indicators"][0],
                "warning_threshold": 0.07,
                "upper_bound": 0.05,
                "is_hard_falsifier": True,
            }
        ],
    }
    validator.validate(extended_payload)
