"""Lixinger adapters for manufacturing P3: revenue constitution (segments) and operating data."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from equity_valuation_risk.common.lixinger_client import query_json
from equity_valuation_risk.core.observations import (
    DateOnlyPitPolicy,
    ObservationStatus,
    parse_optional_float,
    resolve_date_only_known_at,
)
from equity_valuation_risk.common.numerics import safe_float

PostFn = Callable[[str, dict[str, Any]], list[dict[str, Any]]]

CANONICAL_UNIT_MAP: dict[str, str] = {
    "吨": "ton",
    "万吨": "10k_ton",
    "千克": "kg",
    "公斤": "kg",
    "台": "unit",
    "万台": "10k_unit",
    "辆": "vehicle",
    "万辆": "10k_vehicle",
    "gwh": "GWh",
    "mwh": "MWh",
    "kwh": "kWh",
    "平方米": "sqm",
    "万平方米": "10k_sqm",
    "件": "piece",
    "万件": "10k_piece",
}

_VOLUME_KEYWORDS = ("销量", "产量", "出货", "产能", "销售量", "生产量", "volume", "shipment", "capacity")


def normalize_operating_unit(unit_text: str | None) -> tuple[str, bool]:
    """Normalize known manufacturing units while preserving unknown raw units explicitly."""
    if not unit_text or not isinstance(unit_text, str) or not unit_text.strip():
        return ("unknown", False)
    cleaned = unit_text.strip()
    canonical = CANONICAL_UNIT_MAP.get(cleaned) or CANONICAL_UNIT_MAP.get(cleaned.lower())
    if canonical:
        return (canonical, True)
    return (cleaned, False)


@dataclass(frozen=True)
class SegmentObservation:
    """Revenue, cost, and gross margin record for a single business/geographic segment."""

    instrument_id: str
    period_end: str
    declaration_date: str | None
    known_at: str | None
    classify_type: str
    item_name: str
    parent_item_name: str | None
    revenue: float | None
    revenue_status: ObservationStatus
    revenue_pct: float | None
    costs: float | None
    costs_status: ObservationStatus
    gross_margin: float | None


@dataclass(frozen=True)
class OperatingMetricObservation:
    """Physical operating metric record (sales volume, output, capacity, ASP)."""

    instrument_id: str
    period_start: str | None
    period_end: str
    declaration_date: str | None
    known_at: str | None
    item_name: str
    parent_item_name: str | None
    unit_raw: str
    unit_canonical: str
    is_unit_normalized: bool
    value: float | None
    status: ObservationStatus


@dataclass(frozen=True)
class SegmentReconciliation:
    """Reconciliation of top-level segments against consolidated revenue."""

    classify_type: str
    consolidated_revenue: float
    segment_sum: float
    residual_elimination: float
    residual_pct: float
    within_tolerance: bool
    segment_count: int


def _default_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    resp = query_json(endpoint, payload)
    data = resp.get('data') if isinstance(resp, dict) else resp
    return data if isinstance(data, list) else []


class LixingerOperatingClient:
    """Injectable Lixinger client for operation-revenue-constitution and operating-data."""

    def __init__(
        self,
        post_fn: PostFn | None = None,
        *,
        pit_policy: DateOnlyPitPolicy = DateOnlyPitPolicy.END_OF_DAY_CST,
    ) -> None:
        self._post = post_fn or _default_post
        self._pit_policy = pit_policy

    def fetch_revenue_constitution(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[SegmentObservation]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/operation-revenue-constitution", payload)
        out: list[SegmentObservation] = []
        for row in rows:
            period_end = str(row.get("date") or "")
            decl = str(row.get("declarationDate")) if row.get("declarationDate") else None
            known_at = resolve_date_only_known_at(decl, ingested_at, self._pit_policy)
            for item in row.get("dataList") or []:
                if not isinstance(item, dict):
                    continue
                rev, rev_status = parse_optional_float(item.get("revenue"))
                cost, cost_status = parse_optional_float(item.get("costs"))
                rev_pct, _ = parse_optional_float(item.get("revenuePercentage"))
                gm, _ = parse_optional_float(item.get("grossProfitMargin"))
                parent = item.get("parentItemName")
                out.append(
                    SegmentObservation(
                        instrument_id=stock_code,
                        period_end=period_end,
                        declaration_date=decl,
                        known_at=known_at,
                        classify_type=str(item.get("classifyType") or "unspecified"),
                        item_name=str(item.get("itemName") or ""),
                        parent_item_name=str(parent) if parent is not None and str(parent) != "" else None,
                        revenue=rev,
                        revenue_status=rev_status,
                        revenue_pct=rev_pct,
                        costs=cost,
                        costs_status=cost_status,
                        gross_margin=gm,
                    )
                )
        return out

    def fetch_operating_data(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[OperatingMetricObservation]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/operating-data", payload)
        out: list[OperatingMetricObservation] = []
        for row in rows:
            period_end = str(row.get("date") or "")
            period_start = str(row.get("startDate")) if row.get("startDate") else None
            decl = str(row.get("declarationDate")) if row.get("declarationDate") else None
            known_at = resolve_date_only_known_at(decl, ingested_at, self._pit_policy)
            for item in row.get("dataList") or []:
                if not isinstance(item, dict):
                    continue
                val, status = parse_optional_float(item.get("value"))
                unit_raw = str(item.get("unitText") or "")
                unit_canon, is_norm = normalize_operating_unit(unit_raw)
                parent = item.get("parentItemName")
                out.append(
                    OperatingMetricObservation(
                        instrument_id=stock_code,
                        period_start=period_start,
                        period_end=period_end,
                        declaration_date=decl,
                        known_at=known_at,
                        item_name=str(item.get("itemName") or ""),
                        parent_item_name=str(parent) if parent is not None and str(parent) != "" else None,
                        unit_raw=unit_raw,
                        unit_canonical=unit_canon,
                        is_unit_normalized=is_norm,
                        value=val,
                        status=status,
                    )
                )
        return out


def reconcile_segments_to_consolidated(
    segments: Sequence[SegmentObservation],
    consolidated_revenue: float,
    *,
    classify_type: str,
    tolerance_pct: float = 0.02,
) -> SegmentReconciliation:
    """Sum top-level segments under a classify_type and reconcile against consolidated revenue."""
    top_level = [
        s
        for s in segments
        if s.classify_type == classify_type and s.parent_item_name is None and s.revenue is not None
    ]
    seg_sum = sum(safe_float(s.revenue, 0.0) for s in top_level)
    residual = consolidated_revenue - seg_sum
    residual_pct = abs(residual) / abs(consolidated_revenue) if consolidated_revenue != 0 else 0.0
    return SegmentReconciliation(
        classify_type=classify_type,
        consolidated_revenue=consolidated_revenue,
        segment_sum=seg_sum,
        residual_elimination=residual,
        residual_pct=residual_pct,
        within_tolerance=residual_pct <= tolerance_pct,
        segment_count=len(top_level),
    )


def check_manufacturing_volume_readiness(
    operating_metrics: Sequence[OperatingMetricObservation],
) -> dict[str, Any]:
    """Determine if disclosed volume metrics support a volume-price-cost model or require fallback."""
    volume_items = [
        m
        for m in operating_metrics
        if m.value is not None
        and m.status is ObservationStatus.REPORTED
        and any(kw in m.item_name.lower() for kw in _VOLUME_KEYWORDS)
    ]
    if volume_items:
        return {
            "ready": True,
            "volume_metric_count": len(volume_items),
            "fallback_method": "",
            "blocked_metrics": [],
        }
    return {
        "ready": False,
        "volume_metric_count": 0,
        "fallback_method": "fallback_to_revenue_growth_assumption",
        "blocked_metrics": ["segment_volume_price_model"],
        "gap": {
            "gap_id": "operating_forecast.unit_volume",
            "module": "operating_forecast",
            "missing_field": "operating_data.sales_volume",
            "missing_reason": "not_disclosed",
            "blocked_metrics": ["segment_volume_price_model"],
            "fallback_method": "fallback_to_revenue_growth_assumption",
            "remediation": "从年报经营情况讨论与分析人工补录分产品销量与产能利用率。",
        },
    }


__all__ = [
    "CANONICAL_UNIT_MAP",
    "LixingerOperatingClient",
    "OperatingMetricObservation",
    "SegmentObservation",
    "SegmentReconciliation",
    "check_manufacturing_volume_readiness",
    "normalize_operating_unit",
    "reconcile_segments_to_consolidated",
]
