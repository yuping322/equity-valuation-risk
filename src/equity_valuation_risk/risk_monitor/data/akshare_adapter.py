#!/usr/bin/env python3
"""Optional AkShare adapter with per-call timeout guard and negative-cache protection."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from typing import Any, Callable

from .cache import RateLimiter, TTLCache
from equity_valuation_risk.common.numerics import safe_float

_FETCH_ERROR = object()


class AkShareAdapter:
    """Graceful AkShare data provider with strict per-call timeout and offline fallback."""

    def __init__(
        self,
        cache: TTLCache | None = None,
        rate_limiter: RateLimiter | None = None,
        ak_module: Any | None = None,
        enabled: bool = True,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.cache = cache or TTLCache(":memory:")
        self.rate_limiter = rate_limiter or RateLimiter(calls_per_second=2.0)
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.last_error: str | None = None
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="akshare")
        if not enabled:
            self._ak = None
        elif ak_module is not None:
            self._ak = ak_module
        else:
            try:
                import akshare as ak  # type: ignore
                self._ak = ak
            except ImportError:
                self._ak = None

    @property
    def is_available(self) -> bool:
        return self._ak is not None

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _run_with_timeout(self, fn: Callable[[], Any], label: str) -> Any:
        self.last_error = None
        future = self._executor.submit(fn)
        try:
            return future.result(timeout=self.timeout_seconds)
        except FuturesTimeoutError:
            future.cancel()
            self.last_error = f"akshare:{label} timed out after {self.timeout_seconds}s"
            return _FETCH_ERROR
        except Exception as exc:
            future.cancel()
            self.last_error = f"akshare:{label} failed: {exc}"
            return _FETCH_ERROR

    def fetch_restricted_releases(
        self, code: str, as_of_date: str, horizon_days: int = 90
    ) -> list[dict[str, Any]]:
        """Fetch upcoming restricted share unlock events within [as_of_date, as_of_date + horizon_days]."""
        if not self.is_available:
            return []
        start_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        end_dt = start_dt + timedelta(days=horizon_days)
        params = {
            "start_date": start_dt.strftime("%Y%m%d"),
            "end_date": end_dt.strftime("%Y%m%d"),
        }
        cache_key = TTLCache.make_key("ak:restricted_release", params)
        rows = self.cache.get(cache_key)
        if rows is None:
            self.rate_limiter.wait()

            def _fetch() -> list[dict[str, Any]]:
                assert self._ak is not None
                df = self._ak.stock_restricted_release_detail_em(**params)
                return df.to_dict("records") if df is not None and len(df) > 0 else []

            res = self._run_with_timeout(_fetch, "restricted_release")
            if res is _FETCH_ERROR:
                return []
            rows = res
            self.cache.set(cache_key, rows, ttl_seconds=43200)

        return [
            r for r in rows
            if str(r.get("股票代码", r.get("code", ""))).strip() == code
        ]

    def fetch_orderbook_top5_amount(self, code: str) -> float | None:
        """Fetch live top-5 bid depth notional (CNY) via stock_bid_ask_em."""
        if not self.is_available:
            return None
        cache_key = TTLCache.make_key("ak:bid_ask", {"code": code})
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached.get("top5_bid_amount")

        self.rate_limiter.wait()

        def _fetch() -> float | None:
            assert self._ak is not None
            df = self._ak.stock_bid_ask_em(symbol=code)
            if df is None or len(df) == 0:
                return None
            kv = dict(zip(df.iloc[:, 0].astype(str), df.iloc[:, 1], strict=False))
            total = 0.0
            for lvl in range(1, 6):
                p = safe_float(kv.get(f"buy_{lvl}", 0), 0)
                v = safe_float(kv.get(f"buy_{lvl}_vol", 0), 0) * 100.0
                total += p * v
            return total if total > 0 else None

        res = self._run_with_timeout(_fetch, f"bid_ask({code})")
        if res is _FETCH_ERROR:
            return None
        self.cache.set(cache_key, {"top5_bid_amount": res}, ttl_seconds=300)
        return res

    def fetch_st_codes(self) -> set[str]:
        """Fetch current ST / *ST stock codes."""
        if not self.is_available:
            return set()
        cache_key = TTLCache.make_key("ak:st_list", {})
        cached = self.cache.get(cache_key)
        if cached is not None:
            return set(cached)

        self.rate_limiter.wait()

        def _fetch() -> list[str]:
            assert self._ak is not None
            df = self._ak.stock_zh_a_st_em()
            return (
                [str(x).strip() for x in df["代码"].tolist()]
                if df is not None and "代码" in df.columns
                else []
            )

        res = self._run_with_timeout(_fetch, "st_list")
        if res is _FETCH_ERROR:
            return set()
        self.cache.set(cache_key, res, ttl_seconds=43200)
        return set(res)
