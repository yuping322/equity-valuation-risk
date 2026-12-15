#!/usr/bin/env python3
"""Lixinger OpenAPI batched & PIT-safe data adapter using standalone HTTP client."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from equity_valuation_risk.common.lixinger_client import query_json as _default_query_json
from equity_valuation_risk.common.lixinger_client import resolve_lixinger_token

from .cache import RateLimiter, TTLCache


def _pit_filter(records: list[dict[str, Any]], as_of_date: str) -> list[dict[str, Any]]:
    """Filter records strictly by Point-in-Time date <= as_of_date.

    Prefers announcement/declaration date over report period date to avoid look-ahead bias.
    """
    filtered: list[dict[str, Any]] = []
    for rec in records:
        pit_dt = (
            rec.get("announcementDate")
            or rec.get("declarationDate")
            or rec.get("reportDate")
            or rec.get("date")
            or ""
        )
        pit_str = str(pit_dt)[:10]
        if not pit_str or pit_str <= as_of_date:
            filtered.append(rec)
    return filtered


class LixingerAdapter:
    """Batched, rate-limited, TTL-cached adapter for Lixinger OpenAPI endpoints."""

    def __init__(
        self,
        cache: TTLCache | None = None,
        rate_limiter: RateLimiter | None = None,
        query_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        batch_size: int = 50,
        enabled: bool = True,
        token: str | None = None,
    ) -> None:
        self.cache = cache or TTLCache(":memory:")
        self.rate_limiter = rate_limiter or RateLimiter(calls_per_second=4.0)
        self.enabled = enabled
        self._token = token
        self._is_custom_query_fn = query_fn is not None
        if not enabled:
            self._query_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None
        elif query_fn is not None:
            self._query_fn = query_fn
        else:
            self._query_fn = lambda endpoint, params: _default_query_json(
                endpoint, params, token=self._token
            )
        self.batch_size = max(1, min(batch_size, 100))

    @property
    def is_available(self) -> bool:
        if not self.enabled or self._query_fn is None:
            return False
        # Allow injected mock query_fn in tests even without env token
        if self._is_custom_query_fn:
            return True
        return bool(resolve_lixinger_token(self._token))

    def _call(self, endpoint: str, params: dict[str, Any], ttl_seconds: int = 14400) -> list[dict[str, Any]]:
        if not self.is_available or self._query_fn is None:
            return []
        cache_key = TTLCache.make_key(f"lixinger:{endpoint}", params)
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        self.rate_limiter.wait()
        resp = self._query_fn(endpoint, dict(params))

        if not isinstance(resp, dict) or resp.get("code", 0) not in (0, 1):
            return []
        data = resp.get("data", [])
        if not isinstance(data, list):
            return []
        self.cache.set(cache_key, data, ttl_seconds)
        return data

    def fetch_company_basic(self, codes: list[str]) -> dict[str, dict[str, Any]]:
        """Batch fetch company metadata (including ST status and name)."""
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(codes), self.batch_size):
            chunk = codes[i : i + self.batch_size]
            rows = self._call("cn/company", {"stockCodes": chunk}, ttl_seconds=43200)
            for row in rows:
                code = str(row.get("stockCode", "")).strip()
                if code:
                    out[code] = row
        return out

    def fetch_candlestick(
        self, code: str, as_of_date: str, lookback_days: int = 45
    ) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        rows = self._call(
            "cn/company/candlestick",
            {
                "stockCode": code,
                "type": "ex_rights",
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=3600,
        )
        rows = _pit_filter(rows, as_of_date)
        rows.sort(key=lambda r: str(r.get("date", ""))[:10])
        return rows

    @staticmethod
    def _group_by_fs_type(
        codes: list[str], basic_map: dict[str, dict[str, Any]] | None
    ) -> dict[str, list[str]]:
        allowed = {"non_financial", "bank", "insurance", "securities", "other_financial"}
        groups: dict[str, list[str]] = {}
        bmap = basic_map or {}
        for code in codes:
            raw_type = str(bmap.get(code, {}).get("fsType") or "non_financial").strip().lower()
            fs_type = raw_type if raw_type in allowed else "non_financial"
            groups.setdefault(fs_type, []).append(code)
        return groups

    def fetch_fundamental(
        self,
        codes: list[str],
        as_of_date: str,
        basic_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Batch fetch float market cap and valuation metrics routed by fsType."""
        out: dict[str, dict[str, Any]] = {}
        for fs_type, type_codes in self._group_by_fs_type(codes, basic_map).items():
            for i in range(0, len(type_codes), self.batch_size):
                chunk = type_codes[i : i + self.batch_size]
                rows = self._call(
                    f"cn/company/fundamental/{fs_type}",
                    {
                        "stockCodes": chunk,
                        "date": as_of_date,
                        "metricsList": ["mc", "cmc", "fmc", "pe_ttm", "pb"],
                    },
                    ttl_seconds=14400,
                )
                for row in rows:
                    code = str(row.get("stockCode", "")).strip()
                    if code:
                        out[code] = row
        return out

    def fetch_financial_statements(
        self,
        codes: list[str],
        as_of_date: str,
        lookback_years: int = 4,
        basic_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch fetch PIT-filtered financial statement metrics routed by fsType."""
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=365 * lookback_years + 120)
        grouped: dict[str, list[dict[str, Any]]] = {c: [] for c in codes}
        for fs_type, type_codes in self._group_by_fs_type(codes, basic_map).items():
            for i in range(0, len(type_codes), self.batch_size):
                chunk = type_codes[i : i + self.batch_size]
                rows = self._call(
                    f"cn/company/fs/{fs_type}",
                    {
                        "stockCodes": chunk,
                        "startDate": start_dt.strftime("%Y-%m-%d"),
                        "endDate": as_of_date,
                        "metricsList": [
                            "q.bs.gw.t",                # 商誉
                            "q.bs.teatoshopc.t",        # 归母净资产
                            "q.ps.npatoshopc.t",        # 归母净利润
                            "q.ps.npadnrpatoshaopc.t",  # 扣非归母净利润
                            "q.ps.oi.t",                # 营业收入
                            "q.cfs.ncffoa.t",           # 经营活动现金流净额
                        ],
                    },
                    ttl_seconds=86400,
                )
                for row in _pit_filter(rows, as_of_date):
                    code = str(row.get("stockCode", "")).strip()
                    if code in grouped:
                        grouped[code].append(row)
        for code in grouped:
            grouped[code].sort(key=lambda r: str(r.get("date", ""))[:10])
        return grouped

    def fetch_pledge(self, code: str, as_of_date: str) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=180)
        rows = self._call(
            "cn/company/pledge",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=43200,
        )
        rows = _pit_filter(rows, as_of_date)
        rows.sort(key=lambda r: str(r.get("date", ""))[:10])
        return rows

    def fetch_margin(self, code: str, as_of_date: str, lookback_days: int = 40) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        rows = self._call(
            "cn/company/margin-trading-and-securities-lending",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=14400,
        )
        rows = _pit_filter(rows, as_of_date)
        rows.sort(key=lambda r: str(r.get("date", ""))[:10])
        return rows

    def fetch_shareholders(self, code: str, as_of_date: str) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=450)
        rows = self._call(
            "cn/company/majority-shareholders",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=86400,
        )
        rows = _pit_filter(rows, as_of_date)
        rows.sort(key=lambda r: str(r.get("date", ""))[:10])
        return rows

    def fetch_block_deals(self, code: str, as_of_date: str, lookback_days: int = 30) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        rows = self._call(
            "cn/company/block-deal",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=14400,
        )
        return _pit_filter(rows, as_of_date)

    def fetch_announcements(
        self, code: str, as_of_date: str, lookback_days: int = 30
    ) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        rows = self._call(
            "cn/company/announcement",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=1800,
        )
        return _pit_filter(rows, as_of_date)

    def fetch_trading_abnormal(
        self, code: str, as_of_date: str, lookback_days: int = 10
    ) -> list[dict[str, Any]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        rows = self._call(
            "cn/company/trading-abnormal",
            {
                "stockCode": code,
                "startDate": start_dt.strftime("%Y-%m-%d"),
                "endDate": as_of_date,
            },
            ttl_seconds=3600,
        )
        return _pit_filter(rows, as_of_date)

    def fetch_inquiries_and_measures(
        self, code: str, as_of_date: str, lookback_days: int = 365
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        end_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = end_dt - timedelta(days=lookback_days)
        params = {
            "stockCode": code,
            "startDate": start_dt.strftime("%Y-%m-%d"),
            "endDate": as_of_date,
        }
        inquiries = _pit_filter(self._call("cn/company/inquiry", params, ttl_seconds=14400), as_of_date)
        measures = _pit_filter(self._call("cn/company/measures", params, ttl_seconds=14400), as_of_date)
        return inquiries, measures
