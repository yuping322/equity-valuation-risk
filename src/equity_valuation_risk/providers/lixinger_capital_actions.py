"""Lixinger adapters for capital actions: dividends, allotments, and equity changes."""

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


@dataclass(frozen=True)
class DividendRecord:
    """Cash dividend and bonus share corporate action record."""

    instrument_id: str
    announcement_date: str | None
    fs_end_date: str | None
    known_at: str | None
    currency: str
    dividend_per_share: float | None
    dividend_per_share_status: ObservationStatus
    dividend_amount: float | None
    dividend_amount_status: ObservationStatus
    annual_net_profit: float | None
    payout_ratio: float | None
    register_date: str | None = None
    ex_date: str | None = None
    payment_date: str | None = None
    content: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "announcement_date": self.announcement_date,
            "fs_end_date": self.fs_end_date,
            "known_at": self.known_at,
            "currency": self.currency,
            "dividend_per_share": self.dividend_per_share,
            "dividend_per_share_status": self.dividend_per_share_status.value,
            "dividend_amount": self.dividend_amount,
            "dividend_amount_status": self.dividend_amount_status.value,
            "annual_net_profit": self.annual_net_profit,
            "payout_ratio": self.payout_ratio,
            "register_date": self.register_date,
            "ex_date": self.ex_date,
            "payment_date": self.payment_date,
            "content": self.content,
        }


@dataclass(frozen=True)
class AllotmentRecord:
    """Rights issue / allotment record."""

    instrument_id: str
    announcement_date: str | None
    ex_date: str | None
    known_at: str | None
    currency: str
    allotment_ratio: float | None
    allotment_price: float | None
    allotment_shares: float | None


@dataclass(frozen=True)
class EquityChangeRecord:
    """Share capital change record for dilution and buyback/cancellation tracking."""

    instrument_id: str
    effective_date: str
    declaration_date: str | None
    known_at: str | None
    change_reason: str
    capitalization: float | None
    capitalization_status: ObservationStatus
    outstanding_shares_a: float | None
    limited_shares_a: float | None
    outstanding_shares_h: float | None
    capitalization_change_ratio: float | None


def _default_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    resp = query_json(endpoint, payload)
    data = resp.get('data') if isinstance(resp, dict) else resp
    return data if isinstance(data, list) else []


class LixingerCapitalActionsClient:
    """Injectable Lixinger client for dividend, allotment, and equity-change endpoints."""

    def __init__(
        self,
        post_fn: PostFn | None = None,
        *,
        pit_policy: DateOnlyPitPolicy = DateOnlyPitPolicy.END_OF_DAY_CST,
    ) -> None:
        self._post = post_fn or _default_post
        self._pit_policy = pit_policy

    def fetch_dividends(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[DividendRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/dividend", payload)
        out: list[DividendRecord] = []
        for row in rows:
            ann_date = str(row.get("date")) if row.get("date") else None
            dps, dps_status = parse_optional_float(row.get("dividend"))
            amt, amt_status = parse_optional_float(row.get("dividendAmount"))
            np_val, _ = parse_optional_float(row.get("annualNetProfit"))
            payout, _ = parse_optional_float(row.get("annualNetProfitDividendRatio"))
            out.append(
                DividendRecord(
                    instrument_id=stock_code,
                    announcement_date=ann_date,
                    fs_end_date=str(row.get("fsEndDate")) if row.get("fsEndDate") else None,
                    known_at=resolve_date_only_known_at(ann_date, ingested_at, self._pit_policy),
                    currency=str(row.get("currency") or "CNY"),
                    dividend_per_share=dps,
                    dividend_per_share_status=dps_status,
                    dividend_amount=amt,
                    dividend_amount_status=amt_status,
                    annual_net_profit=np_val,
                    payout_ratio=payout,
                    register_date=str(row.get("registerDate")) if row.get("registerDate") else None,
                    ex_date=str(row.get("exDate")) if row.get("exDate") else None,
                    payment_date=str(row.get("paymentDate")) if row.get("paymentDate") else None,
                    content=str(row.get("content") or ""),
                )
            )
        return out

    def fetch_allotments(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[AllotmentRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/allotment", payload)
        out: list[AllotmentRecord] = []
        for row in rows:
            ann_date = str(row.get("date")) if row.get("date") else None
            out.append(
                AllotmentRecord(
                    instrument_id=stock_code,
                    announcement_date=ann_date,
                    ex_date=str(row.get("exDate")) if row.get("exDate") else None,
                    known_at=resolve_date_only_known_at(ann_date, ingested_at, self._pit_policy),
                    currency=str(row.get("currency") or "CNY"),
                    allotment_ratio=parse_optional_float(row.get("allotmentRatio"))[0],
                    allotment_price=parse_optional_float(row.get("allotmentPrice"))[0],
                    allotment_shares=parse_optional_float(row.get("allotmentShares"))[0],
                )
            )
        return out

    def fetch_equity_changes(
        self,
        stock_code: str,
        start_date: str,
        ingested_at: str,
        *,
        end_date: str | None = None,
        limit: int | None = None,
    ) -> list[EquityChangeRecord]:
        payload: dict[str, Any] = {"stockCode": stock_code, "startDate": start_date}
        if end_date:
            payload["endDate"] = end_date
        if limit is not None:
            payload["limit"] = limit

        rows = self._post("cn/company/equity-change", payload)
        out: list[EquityChangeRecord] = []
        for row in rows:
            decl = str(row.get("declarationDate")) if row.get("declarationDate") else None
            eff = str(row.get("date") or "")
            cap, cap_status = parse_optional_float(row.get("capitalization"))
            out.append(
                EquityChangeRecord(
                    instrument_id=stock_code,
                    effective_date=eff,
                    declaration_date=decl,
                    known_at=resolve_date_only_known_at(decl or eff or None, ingested_at, self._pit_policy),
                    change_reason=str(row.get("changeReason") or ""),
                    capitalization=cap,
                    capitalization_status=cap_status,
                    outstanding_shares_a=parse_optional_float(row.get("outstandingSharesA"))[0],
                    limited_shares_a=parse_optional_float(row.get("limitedSharesA"))[0],
                    outstanding_shares_h=parse_optional_float(row.get("outstandingSharesH"))[0],
                    capitalization_change_ratio=parse_optional_float(row.get("capitalizationChangeRatio"))[0],
                )
            )
        return out


def align_dividends_by_fiscal_year(dividends: Sequence[DividendRecord]) -> dict[int, dict[str, Any]]:
    """Aggregate cash dividends by fiscal year (from fs_end_date) while separating proposal vs execution."""
    grouped: dict[int, dict[str, Any]] = {}
    for rec in dividends:
        if not rec.fs_end_date or len(rec.fs_end_date) < 4:
            continue
        try:
            fy = int(str(rec.fs_end_date)[:4])
        except (TypeError, ValueError):
            continue
        bucket = grouped.setdefault(
            fy,
            {
                "fiscal_year": fy,
                "total_dividend_amount": 0.0,
                "total_dividend_per_share": 0.0,
                "executed_count": 0,
                "proposed_only_count": 0,
                "records": [],
            },
        )
        is_exec = bool(rec.ex_date or rec.payment_date)
        if is_exec:
            bucket["executed_count"] += 1
        else:
            bucket["proposed_only_count"] += 1
        bucket["records"].append(rec.to_dict())

    from equity_valuation_risk.common.numerics import finite_float as _ff_div

    # Sum without double-counting a board proposal when an executed record already covers the same fs_end_date & positive DPS
    for bucket in grouped.values():
        exec_keys: set[tuple[str, float]] = set()
        for rdict in bucket["records"]:
            if rdict.get("ex_date") or rdict.get("payment_date"):
                _dps = _ff_div(rdict.get("dividend_per_share"))
                if _dps is not None and _dps > 0:
                    exec_keys.add((str(rdict.get("fs_end_date") or ""), round(_dps, 6)))
        for rdict in bucket["records"]:
            is_exec = bool(rdict.get("ex_date") or rdict.get("payment_date"))
            _dps = _ff_div(rdict.get("dividend_per_share"))
            if (
                not is_exec
                and _dps is not None
                and _dps > 0
                and (str(rdict.get("fs_end_date") or ""), round(_dps, 6)) in exec_keys
            ):
                continue
            _amt = _ff_div(rdict.get("dividend_amount"))
            if _amt is not None:
                bucket["total_dividend_amount"] += _amt
            if _dps is not None:
                bucket["total_dividend_per_share"] += _dps
    return grouped


def summarize_share_dilution(
    equity_changes: Sequence[EquityChangeRecord],
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Summarize cumulative share count change and classify dilution vs buyback/cancellation."""
    s_cut = str(start_date)[:10]
    e_cut = str(end_date)[:10]
    in_window = sorted(
        [
            r
            for r in equity_changes
            if r.effective_date and s_cut <= str(r.effective_date)[:10] <= e_cut and r.capitalization is not None
        ],
        key=lambda r: str(r.effective_date)[:10],
    )
    if len(in_window) < 2:
        return {
            "start_date": start_date,
            "end_date": end_date,
            "sample_count": len(in_window),
            "start_shares": in_window[0].capitalization if in_window else None,
            "end_shares": in_window[-1].capitalization if in_window else None,
            "net_change_pct": None,
            "classification": "insufficient_data",
            "reasons": [r.change_reason for r in in_window if r.change_reason],
        }

    start_shares = safe_float(in_window[0].capitalization, 0.0)
    end_shares = safe_float(in_window[-1].capitalization, 0.0)
    net_change_pct = (end_shares - start_shares) / start_shares if start_shares > 0 else None
    reasons = [r.change_reason for r in in_window if r.change_reason]
    if net_change_pct is None:
        classification = "invalid_base"
    elif net_change_pct > 0.005:
        classification = "net_dilution"
    elif net_change_pct < -0.005:
        classification = "net_buyback_cancellation"
    else:
        classification = "stable"

    return {
        "start_date": start_date,
        "end_date": end_date,
        "sample_count": len(in_window),
        "start_shares": start_shares,
        "end_shares": end_shares,
        "net_change_pct": net_change_pct,
        "classification": classification,
        "reasons": reasons,
    }


__all__ = [
    "AllotmentRecord",
    "DividendRecord",
    "EquityChangeRecord",
    "LixingerCapitalActionsClient",
    "align_dividends_by_fiscal_year",
    "summarize_share_dilution",
]
