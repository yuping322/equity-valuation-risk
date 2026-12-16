"""Lixinger announcement event adapter with canonical ResearchEventType routing and idempotent keys."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from equity_valuation_risk.common.lixinger_client import query_json
from equity_valuation_risk.core.observations import (
    DateOnlyPitPolicy,
    resolve_date_only_known_at,
)

PostFn = Callable[[str, dict[str, Any]], list[dict[str, Any]]]


class ResearchEventType(str, Enum):
    """Canonical event classification aligned with fundamental research triggers."""

    PERIODIC_REPORT = "periodic_report"
    EARNINGS_PREANNOUNCEMENT = "earnings_preannouncement"
    OPERATING_DATA_RELEASE = "operating_data_release"
    INQUIRY_OR_RISK_NOTICE = "inquiry_or_risk_notice"
    CAPITAL_ACTION = "capital_action"
    OTHER = "other"


LIXINGER_TYPE_PRIORITY: tuple[tuple[str, ResearchEventType], ...] = (
    ("fs", ResearchEventType.PERIODIC_REPORT),
    ("fsfc", ResearchEventType.EARNINGS_PREANNOUNCEMENT),
    ("o_d", ResearchEventType.OPERATING_DATA_RELEASE),
    ("i_l", ResearchEventType.INQUIRY_OR_RISK_NOTICE),
    ("c_rp", ResearchEventType.INQUIRY_OR_RISK_NOTICE),
    ("eac", ResearchEventType.CAPITAL_ACTION),
    ("srp", ResearchEventType.CAPITAL_ACTION),
    ("spo", ResearchEventType.CAPITAL_ACTION),
    ("sa", ResearchEventType.CAPITAL_ACTION),
    ("so", ResearchEventType.CAPITAL_ACTION),
)


def map_lixinger_announcement_types(raw_types: Sequence[str]) -> ResearchEventType:
    """Map Lixinger announcement ``types`` array to canonical ResearchEventType."""
    normalized = {str(t).strip().lower() for t in raw_types if t}
    for code, event_type in LIXINGER_TYPE_PRIORITY:
        if code in normalized:
            return event_type
    return ResearchEventType.OTHER


def compute_event_key(instrument_id: str, source: str, link_url: str, date_str: str, link_text: str) -> str:
    """Compute a deterministic idempotent event key."""
    anchor = link_url.strip() if link_url and link_url.strip() else f"{date_str}|{link_text.strip()}"
    digest = hashlib.sha256(f"{instrument_id}|{source}|{anchor}".encode()).hexdigest()[:16]
    return f"evt:{instrument_id}:{source}:{digest}"


@dataclass(frozen=True)
class AnnouncementEvent:
    """Normalized corporate announcement event."""

    event_key: str
    instrument_id: str
    source: str
    announcement_date: str | None
    known_at: str | None
    event_type: ResearchEventType
    raw_types: tuple[str, ...]
    link_text: str
    link_url: str
    link_type: str = ""
    merged_sources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_key": self.event_key,
            "instrument_id": self.instrument_id,
            "source": self.source,
            "announcement_date": self.announcement_date,
            "known_at": self.known_at,
            "event_type": self.event_type.value,
            "raw_types": list(self.raw_types),
            "link_text": self.link_text,
            "link_url": self.link_url,
            "link_type": self.link_type,
            "merged_sources": list(self.merged_sources or (self.source,)),
        }


def _default_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    resp = query_json(endpoint, payload)
    data = resp.get('data') if isinstance(resp, dict) else resp
    return data if isinstance(data, list) else []


class LixingerAnnouncementClient:
    """Injectable Lixinger client for ``cn/company/announcement``."""

    def __init__(
        self,
        post_fn: PostFn | None = None,
        *,
        pit_policy: DateOnlyPitPolicy = DateOnlyPitPolicy.END_OF_DAY_CST,
    ) -> None:
        self._post = post_fn or _default_post
        self._pit_policy = pit_policy

    def fetch_announcements(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[AnnouncementEvent]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/announcement", payload)
        out: list[AnnouncementEvent] = []
        for row in rows:
            ann_date = str(row.get("date")) if row.get("date") else None
            raw_types = tuple(str(t) for t in (row.get("types") or []) if t)
            link_text = str(row.get("linkText") or "")
            link_url = str(row.get("linkUrl") or "")
            out.append(
                AnnouncementEvent(
                    event_key=compute_event_key(stock_code, "lixinger", link_url, ann_date or "", link_text),
                    instrument_id=stock_code,
                    source="lixinger",
                    announcement_date=ann_date,
                    known_at=resolve_date_only_known_at(ann_date, ingested_at, self._pit_policy),
                    event_type=map_lixinger_announcement_types(raw_types),
                    raw_types=raw_types,
                    link_text=link_text,
                    link_url=link_url,
                    link_type=str(row.get("linkType") or ""),
                    merged_sources=("lixinger",),
                )
            )
        return out


def deduplicate_events(events: Sequence[AnnouncementEvent]) -> list[AnnouncementEvent]:
    """Deduplicate events by content/URL anchor while preserving order and merging source tags."""
    by_anchor: dict[tuple[str, str], AnnouncementEvent] = {}
    order: list[tuple[str, str]] = []
    for ev in events:
        anchor_val = ev.link_url.strip() or f"{ev.announcement_date}|{ev.link_text.strip()}"
        key = (ev.instrument_id, anchor_val)
        if key not in by_anchor:
            by_anchor[key] = ev
            order.append(key)
        else:
            existing = by_anchor[key]
            sources = tuple(dict.fromkeys([*(existing.merged_sources or (existing.source,)), ev.source]))
            by_anchor[key] = AnnouncementEvent(
                event_key=existing.event_key,
                instrument_id=existing.instrument_id,
                source=existing.source,
                announcement_date=existing.announcement_date,
                known_at=existing.known_at,
                event_type=existing.event_type,
                raw_types=existing.raw_types,
                link_text=existing.link_text,
                link_url=existing.link_url,
                link_type=existing.link_type,
                merged_sources=sources,
            )
    return [by_anchor[k] for k in order]


__all__ = [
    "AnnouncementEvent",
    "LixingerAnnouncementClient",
    "ResearchEventType",
    "compute_event_key",
    "deduplicate_events",
    "map_lixinger_announcement_types",
]
