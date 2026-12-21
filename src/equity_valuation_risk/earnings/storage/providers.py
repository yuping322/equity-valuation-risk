from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime, time, timedelta

from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot


def map_notice_to_t0(notice_dt: datetime, trading_calendar: list[date]) -> date:
    """
    严格 PIT 交易日映射：
    09:15 前公告归属当日（若当日为交易日）；
    09:15 及之后公告一律顺延至下一个交易日作为 T0。
    """
    notice_d = notice_dt.date()
    is_pre_market = notice_dt.time() < time(9, 15)

    for d in trading_calendar:
        if is_pre_market and d >= notice_d:
            return d
        if (not is_pre_market) and d > notice_d:
            return d
    return notice_d + timedelta(days=1)


class MarketDataProvider(ABC):
    """统一数据接入接口（可由 Lixinger + Tushare/AkShare 组合实现）"""

    @abstractmethod
    def fetch_daily_events(self, trade_date: date) -> list[EarningsEventSnapshot]:
        raise NotImplementedError

    @abstractmethod
    def fetch_forward_returns(
        self, stock_code: str, t0_date: date, horizons: list[int] | None = None
    ) -> dict[int, float]:
        raise NotImplementedError
