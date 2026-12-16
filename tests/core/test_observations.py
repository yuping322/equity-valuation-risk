"""Unit tests for canonical Observation model and conservative PIT date alignment."""

from __future__ import annotations

import json
import math

import pytest

from equity_valuation_risk.core.observations import (
    DateOnlyPitPolicy,
    Observation,
    ObservationStatus,
    PeriodBasis,
    parse_optional_float,
    resolve_date_only_known_at,
)


def test_parse_optional_float_preserves_zero_vs_missing_vs_non_finite() -> None:
    assert parse_optional_float(0) == (0.0, ObservationStatus.REPORTED)
    assert parse_optional_float("0.0") == (0.0, ObservationStatus.REPORTED)
    assert parse_optional_float(None) == (None, ObservationStatus.NOT_DISCLOSED)
    assert parse_optional_float("") == (None, ObservationStatus.NOT_DISCLOSED)
    assert parse_optional_float("--") == (None, ObservationStatus.NOT_DISCLOSED)
    assert parse_optional_float(float("nan")) == (None, ObservationStatus.CONFLICT)
    assert parse_optional_float(float("inf")) == (None, ObservationStatus.CONFLICT)
    assert parse_optional_float(True) == (None, ObservationStatus.CONFLICT)


def test_resolve_date_only_known_at_policies() -> None:
    assert (
        resolve_date_only_known_at(
            "2025-08-25",
            "2025-08-25T10:00:00+08:00",
            DateOnlyPitPolicy.END_OF_DAY_CST,
        )
        == "2025-08-25T23:59:59+08:00"
    )
    assert (
        resolve_date_only_known_at(
            "2025-08-25",
            "2025-08-25T10:00:00+08:00",
            DateOnlyPitPolicy.NEXT_DAY_OPEN_CST,
        )
        == "2025-08-26T09:30:00+08:00"
    )
    # Later ingested_at wins
    assert (
        resolve_date_only_known_at(
            "2025-08-25",
            "2025-08-27T12:00:00+08:00",
            DateOnlyPitPolicy.END_OF_DAY_CST,
        )
        == "2025-08-27T12:00:00+08:00"
    )
    assert resolve_date_only_known_at(None, "2025-08-25T10:00:00+08:00") is None


def test_observation_serialization_and_finite_guard() -> None:
    obs = Observation(
        observation_id="demo-op-2025h1-v1",
        instrument_id="CN:DEMO",
        metric="operating_profit",
        period_start="2025-01-01",
        period_end="2025-06-30",
        basis=PeriodBasis.YTD,
        value=0.0,
        unit="CNY",
        status=ObservationStatus.REPORTED,
        published_at="2025-08-25T19:30:00+08:00",
        ingested_at="2025-08-25T19:35:00+08:00",
        known_at="2025-08-25T19:35:00+08:00",
        source_ref="demo-interim-v1",
        locator="income_statement/operating_profit",
    )
    payload = json.dumps(obs.to_dict(), allow_nan=False)
    assert '"value": 0.0' in payload
    assert '"status": "reported"' in payload

    with pytest.raises(ValueError):
        Observation(
            observation_id="bad",
            instrument_id="CN:DEMO",
            metric="op",
            period_start=None,
            period_end="2025-12-31",
            basis=PeriodBasis.FY,
            value=math.nan,
            unit="CNY",
            status=ObservationStatus.REPORTED,
            published_at=None,
            ingested_at="2025-08-25T19:35:00+08:00",
            known_at=None,
            source_ref="s",
            locator="l",
        )
