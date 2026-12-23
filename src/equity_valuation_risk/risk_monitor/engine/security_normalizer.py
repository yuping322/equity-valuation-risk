#!/usr/bin/env python3
"""A-share security identifier normalizer and board-level trading limit resolver."""

from __future__ import annotations

import re
from dataclasses import dataclass

_CODE_RE = re.compile(r"^(?:(SH|SZ|BJ)\.?(\d{6})|(\d{6})(?:\.(SH|SZ|BJ))?)$", re.IGNORECASE)


@dataclass(frozen=True)
class SecurityInfo:
    raw: str
    code: str          # 6-digit code, e.g. '600519'
    exchange: str      # 'SH' | 'SZ' | 'BJ'
    symbol: str        # canonical symbol, e.g. '600519.SH'
    board: str         # 'MAIN' | 'CHINEXT' | 'STAR' | 'BSE'
    is_st: bool = False
    name: str = ""

    @property
    def limit_pct(self) -> float:
        """Daily price limit percentage by A-share board and ST status."""
        if self.board == "BSE":
            return 0.30
        if self.board in {"STAR", "CHINEXT"}:
            return 0.20  # STAR & ChiNext ST stocks also have 20% limit
        return 0.05 if self.is_st else 0.10

    @property
    def revenue_delist_floor_cny(self) -> float:
        """Modern A-share financial delisting revenue floor (CNY)."""
        if self.board == "BSE":
            return 50_000_000.0   # 北交所 5,000 万元
        if self.board in {"STAR", "CHINEXT"}:
            return 100_000_000.0  # 科创板/创业板 1 亿元
        return 300_000_000.0      # 沪深主板 3 亿元

    @property
    def akshare_prefix_symbol(self) -> str:
        return f"{self.exchange.lower()}{self.code}"


def _infer_exchange_and_board(code: str, explicit_ex: str | None) -> tuple[str, str]:
    if code.startswith(("688", "689")):
        return "SH", "STAR"
    if code.startswith(("600", "601", "603", "605")):
        return "SH", "MAIN"
    if code.startswith(("300", "301", "302")):
        return "SZ", "CHINEXT"
    if code.startswith(("000", "001", "002", "003")):
        return "SZ", "MAIN"
    if code.startswith(("43", "83", "87", "88", "92")):
        return "BJ", "BSE"
    ex = (explicit_ex or "SH").upper()
    board = "BSE" if ex == "BJ" else "MAIN"
    return ex, board


def normalize_security(raw: str, name: str = "", is_st: bool | None = None) -> SecurityInfo:
    """Normalize A-share ticker strings into canonical SecurityInfo.

    Accepts: '600519', '600519.SH', 'sh600519', '000001.sz', 'SZ000001', '830799.BJ'.
    """
    cleaned = raw.strip().upper()
    m = _CODE_RE.match(cleaned)
    if not m:
        raise ValueError(f"无法识别的A股证券代码格式: {raw!r}")

    if m.group(2):
        explicit_ex, code = m.group(1), m.group(2)
    else:
        code, explicit_ex = m.group(3), m.group(4)

    exchange, board = _infer_exchange_and_board(code, explicit_ex)
    from equity_valuation_risk.common.numerics import is_cn_st_name

    detected_st = bool(is_st) if is_st is not None else is_cn_st_name(name)

    return SecurityInfo(
        raw=raw,
        code=code,
        exchange=exchange,
        symbol=f"{code}.{exchange}",
        board=board,
        is_st=detected_st,
        name=name,
    )
