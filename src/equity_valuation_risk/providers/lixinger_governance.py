"""Lixinger adapters for governance notices (inquiries/measures) and top-5 customers/suppliers."""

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

PostFn = Callable[[str, dict[str, Any]], list[dict[str, Any]]]

INQUIRY_TYPE_MAP: dict[str, tuple[str, str]] = {
    "il": ("问询函", "high"),
    "olo_prpa": ("定期报告审核意见函", "high"),
    "olo_romarp": ("重大资产重组预案审核意见函", "medium"),
}

MEASURE_TYPE_MAP: dict[str, tuple[str, str]] = {
    "sw": ("监管警示", "medium"),
    "bc": ("通报批评", "high"),
    "pcar": ("公开谴责及认定", "critical"),
    "sl": ("监管工作函", "medium"),
}


@dataclass(frozen=True)
class CounterpartyConcentrationRecord:
    """Top-5 customer or supplier concentration observation."""

    instrument_id: str
    role: str  # "customer" | "supplier"
    period_end: str
    declaration_date: str | None
    known_at: str | None
    top5_ratio: float | None
    top5_ratio_status: ObservationStatus
    top5_amount: float | None
    top5_amount_status: ObservationStatus
    details: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "role": self.role,
            "period_end": self.period_end,
            "declaration_date": self.declaration_date,
            "known_at": self.known_at,
            "top5_ratio": self.top5_ratio,
            "top5_ratio_status": self.top5_ratio_status.value,
            "top5_amount": self.top5_amount,
            "top5_amount_status": self.top5_amount_status.value,
            "details": list(self.details),
        }


@dataclass(frozen=True)
class GovernanceNoticeRecord:
    """Exchange inquiry or regulatory measure record with linkUrl evidence locator."""

    instrument_id: str
    category: str  # "inquiry" | "measure"
    notice_date: str | None
    known_at: str | None
    raw_type: str
    label_zh: str
    severity: str
    link_text: str
    link_url: str
    link_type: str = ""
    referent: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "category": self.category,
            "notice_date": self.notice_date,
            "known_at": self.known_at,
            "raw_type": self.raw_type,
            "label_zh": self.label_zh,
            "severity": self.severity,
            "link_text": self.link_text,
            "link_url": self.link_url,
            "link_type": self.link_type,
            "referent": self.referent,
        }


def _default_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    resp = query_json(endpoint, payload)
    data = resp.get('data') if isinstance(resp, dict) else resp
    return data if isinstance(data, list) else []


class LixingerGovernanceClient:
    """Injectable Lixinger client for customers, suppliers, inquiries, and regulatory measures."""

    def __init__(
        self,
        post_fn: PostFn | None = None,
        *,
        pit_policy: DateOnlyPitPolicy = DateOnlyPitPolicy.END_OF_DAY_CST,
    ) -> None:
        self._post = post_fn or _default_post
        self._pit_policy = pit_policy

    def _fetch_counterparty(
        self,
        endpoint: str,
        role: str,
        top5_key: str,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[CounterpartyConcentrationRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post(endpoint, payload)
        out: list[CounterpartyConcentrationRecord] = []
        for row in rows:
            top5 = row.get(top5_key) or {}
            if isinstance(top5, list):
                top5 = top5[0] if (isinstance(top5, list) and top5 and isinstance(top5[0], dict)) else (top5 if isinstance(top5, dict) else {})
            ratio, ratio_status = parse_optional_float(top5.get("ratio"))
            amount, amount_status = parse_optional_float(top5.get("tradeAmount"))
            decl = row.get("declarationDate")
            known_at = resolve_date_only_known_at(decl, ingested_at, self._pit_policy)
            details_raw = row.get("dataList") or []
            details = tuple(
                {
                    "trader": str(item.get("trader", "")),
                    "ratio": parse_optional_float(item.get("ratio"))[0],
                    "trade_amount": parse_optional_float(item.get("tradeAmount"))[0],
                }
                for item in details_raw
                if isinstance(item, dict)
            )
            out.append(
                CounterpartyConcentrationRecord(
                    instrument_id=stock_code,
                    role=role,
                    period_end=str(row.get("date", "")),
                    declaration_date=str(decl) if decl else None,
                    known_at=known_at,
                    top5_ratio=ratio,
                    top5_ratio_status=ratio_status,
                    top5_amount=amount,
                    top5_amount_status=amount_status,
                    details=details,
                )
            )
        return out

    def fetch_customers(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[CounterpartyConcentrationRecord]:
        return self._fetch_counterparty(
            "cn/company/customers",
            "customer",
            "top5Customer",
            stock_code,
            start_date,
            ingested_at,
            end_date=end_date,
            limit=limit,
        )

    def fetch_suppliers(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[CounterpartyConcentrationRecord]:
        return self._fetch_counterparty(
            "cn/company/suppliers",
            "supplier",
            "top5Supplier",
            stock_code,
            start_date,
            ingested_at,
            end_date=end_date,
            limit=limit,
        )

    def fetch_inquiries(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[GovernanceNoticeRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/inquiry", payload)
        out: list[GovernanceNoticeRecord] = []
        for row in rows:
            raw_type = str(row.get("type", "")).strip()
            label_zh, severity = INQUIRY_TYPE_MAP.get(
                raw_type, (str(row.get("displayTypeText") or raw_type or "问询函"), "medium")
            )
            notice_date = str(row.get("date")) if row.get("date") else None
            out.append(
                GovernanceNoticeRecord(
                    instrument_id=stock_code,
                    category="inquiry",
                    notice_date=notice_date,
                    known_at=resolve_date_only_known_at(notice_date, ingested_at, self._pit_policy),
                    raw_type=raw_type,
                    label_zh=label_zh,
                    severity=severity,
                    link_text=str(row.get("linkText", "")),
                    link_url=str(row.get("linkUrl", "")),
                    link_type=str(row.get("linkType", "")),
                )
            )
        return out

    def fetch_measures(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[GovernanceNoticeRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/measures", payload)
        out: list[GovernanceNoticeRecord] = []
        for row in rows:
            raw_type = str(row.get("type", "")).strip()
            label_zh, severity = MEASURE_TYPE_MAP.get(
                raw_type, (str(row.get("displayTypeText") or raw_type or "监管措施"), "high")
            )
            notice_date = str(row.get("date")) if row.get("date") else None
            out.append(
                GovernanceNoticeRecord(
                    instrument_id=stock_code,
                    category="measure",
                    notice_date=notice_date,
                    known_at=resolve_date_only_known_at(notice_date, ingested_at, self._pit_policy),
                    raw_type=raw_type,
                    label_zh=label_zh,
                    severity=severity,
                    link_text=str(row.get("linkText", "")),
                    link_url=str(row.get("linkUrl", "")),
                    link_type=str(row.get("linkType", "")),
                    referent=str(row.get("referent", "")),
                )
            )
        return out


def build_governance_investigations(
    notices: Sequence[GovernanceNoticeRecord],
    concentrations: Sequence[CounterpartyConcentrationRecord],
    *,
    concentration_threshold: float = 0.50,
) -> list[dict[str, Any]]:
    """Convert governance notices and high counterparty concentration into investigation tasks."""
    tasks: list[dict[str, Any]] = []
    for notice in notices:
        tasks.append(
            {
                "task_type": f"governance_{notice.category}",
                "instrument_id": notice.instrument_id,
                "severity": notice.severity,
                "title": f"{notice.label_zh}: {notice.link_text or notice.raw_type}",
                "notice_date": notice.notice_date,
                "source_url": notice.link_url,
                "required_action": "核查原文及公司回复，判断是否涉及财务还原或治理折价。",
            }
        )
    for rec in concentrations:
        if rec.top5_ratio is not None and rec.top5_ratio >= concentration_threshold:
            tasks.append(
                {
                    "task_type": f"high_{rec.role}_concentration",
                    "instrument_id": rec.instrument_id,
                    "severity": "medium",
                    "title": f"前五大{('客户' if rec.role == 'customer' else '供应商')}占比偏高 ({rec.top5_ratio:.1%})",
                    "period_end": rec.period_end,
                    "top5_ratio": rec.top5_ratio,
                    "required_action": "核查关联方占比、账龄回款及议价能力变化。",
                }
            )
    return tasks


__all__ = [
    "INQUIRY_TYPE_MAP",
    "MEASURE_TYPE_MAP",
    "CounterpartyConcentrationRecord",
    "GovernanceNoticeRecord",
    "LixingerGovernanceClient",
    "build_governance_investigations",
]
