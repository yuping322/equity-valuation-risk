"""Canonical numeric, PIT flag, symbol, JSON, and atomic I/O primitives.

Centralizes defensive helpers to prevent systemic bug classes across EVR:
- ``NaN`` / ``Inf`` / ``bool`` leaking into numeric comparisons or JSON output
- ``0.0`` swallowed by Python ``or`` fallback chains
- ``update_flag`` float-string parsing crashes (``"1.0"`` / ``1.0`` / ``0.0``)
- Share-class ticker truncation (e.g. ``BRK.B`` -> ``BRK``)
- Non-atomic file writes and non-RFC-8259 JSON containing bare ``NaN``/``Infinity``
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_KNOWN_EXCHANGE_SUFFIXES = frozenset(
    {
        "SH",
        "SZ",
        "BJ",
        "SS",
        "HK",
        "US",
        "OQ",
        "N",
        "O",
        "K",
        "SI",
        "T",
        "L",
        "TO",
        "AX",
    }
)


def finite_float(value: Any, default: float | None = None) -> float | None:
    """Return a finite ``float`` or ``default``; rejects ``bool``, ``NaN``, and ``±Inf``."""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return num


def first_finite(*values: Any, default: float | None = None) -> float | None:
    """Return the first finite float among ``values``, preserving exact ``0.0``."""
    for v in values:
        num = finite_float(v)
        if num is not None:
            return num
    return default


def safe_div(
    numerator: Any,
    denominator: Any,
    default: float | None = None,
    *,
    abs_denom: bool = False,
) -> float | None:
    """Divide two finite values safely; returns ``default`` if either is non-finite or denom is 0."""
    num = finite_float(numerator)
    den = finite_float(denominator)
    if num is None or den is None or den == 0.0:
        return default
    if abs_denom:
        den = abs(den)
    res = num / den
    return res if math.isfinite(res) else default


def parse_update_flag(value: Any, default: int = 0) -> int:
    """Parse Tushare/PIT ``update_flag`` cleanly across ``"1"``, ``1``, ``1.0``, ``"1.0"``, ``"0.0"``."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return default
    try:
        f = float(s)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return int(f)


def is_annual_period_tag(
    period_type: Any,
    report_period: Any = None,
    fiscal_year_end_month: int = 12,
) -> bool:
    """Return True if a period represents a full fiscal year (FY/annual or FYE month)."""
    pt = str(period_type or "").strip().upper()
    if pt:
        if pt in {"FY", "ANNUAL", "YEAR", "FULL_YEAR", "12M"}:
            return True
        if pt in {"Q1", "Q2", "Q3", "Q4", "H1", "HY", "INTERIM", "SEMIANNUAL", "9M", "TTM", "LTM"}:
            return False
    rp = str(report_period or "").strip()
    if not rp:
        return False
    if rp.endswith("-12-31"):
        return True
    parts = rp[:10].split("-")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        month = int(parts[1])
        day = int(parts[2])
        fye_m = max(1, min(12, int(fiscal_year_end_month)))
        # Exact FYE month or 52/53-week spillover into first 7 days of next month
        if month == fye_m and day >= 24:
            return True
        next_m = (fye_m % 12) + 1
        if month == next_m and day <= 7:
            return True
    return False


def strip_exchange_suffix(symbol: Any) -> str:
    """Strip known exchange suffixes (e.g. ``.SH``, ``.HK``, ``.US``) without truncating ``BRK.B``."""
    s = str(symbol or "").strip()
    if "." not in s:
        return s
    head, tail = s.rsplit(".", 1)
    if head and tail.upper() in _KNOWN_EXCHANGE_SUFFIXES:
        return head.strip()
    return s


def sanitize_json_value(obj: Any) -> Any:
    """Recursively convert non-finite floats (``NaN``/``±Inf``) to ``None`` for RFC-8259 JSON."""
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json_value(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_json_value(v) for v in obj]
    return obj


def strict_json_dumps(
    obj: Any,
    *,
    ensure_ascii: bool = False,
    indent: int | None = None,
    sort_keys: bool = False,
    default: Any = None,
    sanitize_non_finite: bool = True,
) -> str:
    """Serialize ``obj`` to strict RFC-8259 JSON (``allow_nan=False``), optionally sanitizing non-finite floats."""
    cleaned = sanitize_json_value(obj) if sanitize_non_finite else obj
    return json.dumps(
        cleaned,
        ensure_ascii=ensure_ascii,
        indent=indent,
        sort_keys=sort_keys,
        allow_nan=False,
        default=default,
    )


def atomic_write_text(path: str | Path, content: str, encoding: str = "utf-8") -> Path:
    """Atomically write text to ``path`` using a same-directory temporary file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: str | Path,
    obj: Any,
    *,
    ensure_ascii: bool = False,
    indent: int | None = 2,
    sort_keys: bool = False,
    default: Any = None,
    trailing_newline: bool = True,
    sanitize_non_finite: bool = True,
) -> Path:
    """Atomically write strict RFC-8259 JSON to ``path``."""
    payload = strict_json_dumps(
        obj,
        ensure_ascii=ensure_ascii,
        indent=indent,
        sort_keys=sort_keys,
        default=default,
        sanitize_non_finite=sanitize_non_finite,
    )
    if trailing_newline:
        payload += "\n"
    return atomic_write_text(path, payload)


_CN_ST_NAME_RE = re.compile(r"^(?:\*ST|ST|S\*ST|SST|退市|PT)|退$", re.IGNORECASE)


def finite_int(value: Any, default: int | None = None) -> int | None:
    """Return an ``int`` parsed from a finite numeric value; rejects ``bool``, ``NaN``, and ``±Inf``."""
    num = finite_float(value)
    if num is None:
        return default
    try:
        return int(num)
    except (TypeError, ValueError, OverflowError):
        return default


def is_cn_st_name(name: Any) -> bool:
    """Return True if an A-share security name carries an ST/*ST/PT/delisting marker (not substrings like EAST/BEST)."""
    s = str(name or "").strip()
    if not s:
        return False
    return bool(_CN_ST_NAME_RE.search(s))


def norm_ymd(value: Any) -> str:
    """Normalize a date string/object to compact ``YYYYMMDD``; returns ``""`` if invalid."""
    if value is None or isinstance(value, bool):
        return ""
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "nat", "null"}:
        return ""
    digits = "".join(ch for ch in s[:10] if ch.isdigit())
    if len(digits) == 8 and digits[:4].isdigit() and "1900" <= digits[:4] <= "2100":
        return digits
    return ""


def ensure_utc(dt: datetime | None = None) -> datetime:
    """Return a timezone-aware UTC ``datetime`` (converts naive datetimes as UTC)."""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def safe_float(value: Any, default: float) -> float:
    """Return a finite ``float`` from ``value``, falling back to ``default`` on ``None``/``bool``/``NaN``/``±Inf``."""
    res = finite_float(value)
    return default if res is None else res


def safe_int(value: Any, default: int) -> int:
    """Return an ``int`` from a finite numeric ``value``, falling back to ``default`` on ``None``/``bool``/``NaN``/``±Inf``."""
    res = finite_int(value)
    return default if res is None else res
