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
from datetime import date, datetime, timezone
from collections.abc import Sequence
from zoneinfo import ZoneInfo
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


_PERIOD_LABEL_RE = re.compile(r"^(\d{4})[-_/]?(Q[1-4]|H1|HY|9M|FY)$", re.IGNORECASE)
_PERIOD_SUFFIX_TO_MD: dict[str, str] = {
    "Q1": "03-31",
    "Q2": "06-30",
    "H1": "06-30",
    "HY": "06-30",
    "Q3": "09-30",
    "9M": "09-30",
    "Q4": "12-31",
    "FY": "12-31",
}
_ANNUAL_PERIOD_TYPES: frozenset[str] = frozenset({"FY", "ANNUAL", "YEAR", "FULL_YEAR", "12M"})
_INTERIM_SLOT_MAP: dict[str, str] = {
    "Q1": "Q1",
    "Q2": "H1",
    "H1": "H1",
    "HY": "H1",
    "SEMIANNUAL": "H1",
    "SEMI_ANNUAL": "H1",
    "SEMI-ANNUAL": "H1",
    "Q3": "Q3",
    "9M": "Q3",
}
_NON_ANNUAL_PERIOD_TYPES: frozenset[str] = frozenset({
    "Q1", "Q2", "Q3", "Q4", "H1", "HY", "INTERIM", "QUARTERLY",
    "SEMIANNUAL", "SEMI_ANNUAL", "SEMI-ANNUAL", "9M", "TTM", "LTM",
})


def normalize_period_tag(report_period: Any) -> str:
    """Normalize period tags (``2025FY``, ``2026Q3``, ``20260930``, ``2025``) to ``YYYY-MM-DD``."""
    raw = str(report_period or "").strip()
    if not raw:
        return ""
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return raw[:10]
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    if len(raw) == 4 and raw.isdigit():
        return f"{raw}-12-31"
    m = _PERIOD_LABEL_RE.match(raw)
    if m:
        year, suffix = m.group(1), m.group(2).upper()
        md = _PERIOD_SUFFIX_TO_MD.get(suffix)
        if md:
            return f"{year}-{md}"
    return raw


def period_sort_key(report_period: Any) -> str:
    """Return a chronologically sortable key (``YYYY-MM-DD``) for any report period tag."""
    return normalize_period_tag(report_period)


def infer_period_slot(
    period_type: Any,
    report_period: Any = None,
    fiscal_year_end_month: int = 12,
) -> str:
    """Classify a financial period into canonical slot: ``Q1``, ``H1``, ``Q3``, ``FY``, or ``UNKNOWN``."""
    pt = str(period_type or "").strip().upper()
    rp = str(report_period or "").strip()
    rp_upper = rp.upper()
    fye_m = max(1, min(12, safe_int(fiscal_year_end_month, 12)))

    # 1. Explicit interim period_type always wins
    if pt in _INTERIM_SLOT_MAP:
        return _INTERIM_SLOT_MAP[pt]
    if pt in _NON_ANNUAL_PERIOD_TYPES:
        norm = normalize_period_tag(rp)
        if norm.endswith("-03-31"):
            return "Q1"
        if norm.endswith("-06-30"):
            return "H1"
        if norm.endswith("-09-30"):
            return "Q3"
        return "UNKNOWN"

    # 2. Explicit interim label suffix in report_period (e.g. 2026Q1 / 2026H1 / 2026Q3)
    #    overrides default FinancialPeriod.period_type="FY"
    m = _PERIOD_LABEL_RE.match(rp)
    if m:
        suffix = m.group(2).upper()
        if suffix in _INTERIM_SLOT_MAP:
            return _INTERIM_SLOT_MAP[suffix]
        if suffix in {"FY", "Q4"}:
            return "FY"

    # 2b. Calendar quarter-end dates (-03-31 / -06-30 / -09-30) with default period_type="FY"
    #     and fye_m != month represent interim YTD periods, not annual reports.
    norm = normalize_period_tag(rp)
    if pt in {"", "FY"}:
        if norm.endswith("-03-31") and fye_m != 3:
            return "Q1"
        if norm.endswith("-06-30") and fye_m != 6:
            return "H1"
        if norm.endswith("-09-30") and fye_m != 9:
            return "Q3"

    # 3. Explicit annual period_type (preserving non-Dec FYE dates such as Apple 2024-09-28)
    if pt in _ANNUAL_PERIOD_TYPES:
        return "FY"

    # 4. Infer from report_period date when period_type is absent
    if not rp:
        return "UNKNOWN"
    if rp_upper.endswith("FY") or (len(rp) == 4 and rp.isdigit()):
        return "FY"
    norm = normalize_period_tag(rp)
    if norm.endswith("-12-31"):
        return "FY"
    parts = norm[:10].split("-")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        month = int(parts[1])
        day = int(parts[2])
        if month == fye_m and day >= 24:
            return "FY"
        next_m = (fye_m % 12) + 1
        if month == next_m and day <= 7:
            return "FY"
        if norm.endswith("-03-31"):
            return "Q1"
        if norm.endswith("-06-30"):
            return "H1"
        if norm.endswith("-09-30"):
            return "Q3"
    return "UNKNOWN"


def is_annual_period_tag(
    period_type: Any,
    report_period: Any = None,
    fiscal_year_end_month: int = 12,
) -> bool:
    """Return True if a period represents a full fiscal year (FY/annual or FYE month)."""
    return infer_period_slot(period_type, report_period, fiscal_year_end_month) == "FY"


def period_annualize_factor(
    period_type: Any,
    report_period: Any = None,
    fiscal_year_end_month: int = 12,
) -> float:
    """Return YTD linear annualization multiplier (Q1=4.0, H1=2.0, Q3=4/3, FY=1.0)."""
    slot = infer_period_slot(period_type, report_period, fiscal_year_end_month)
    if slot == "Q1":
        return 4.0
    if slot == "H1":
        return 2.0
    if slot == "Q3":
        return 4.0 / 3.0
    return 1.0


def _period_field(period: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(period, dict):
            val = period.get(name)
        else:
            val = getattr(period, name, None)
        if val is not None:
            return val
    return default


def select_annual_periods(periods: Sequence[Any]) -> list[Any]:
    """Return chronologically sorted full-year (FY) periods from ``periods``."""
    out = [
        p
        for p in periods
        if is_annual_period_tag(
            _period_field(p, "period_type", "basis", default=""),
            _period_field(p, "report_period", "period", default=""),
            safe_int(_period_field(p, "fiscal_year_end_month", default=12), 12),
        )
    ]
    return sorted(
        out,
        key=lambda p: period_sort_key(_period_field(p, "report_period", "period", default="")),
    )


def select_same_slot_periods(periods: Sequence[Any], target: Any) -> list[Any]:
    """Return chronologically sorted periods sharing the same calendar slot (Q1/H1/Q3/FY) as ``target``."""
    target_slot = infer_period_slot(
        _period_field(target, "period_type", "basis", default=""),
        _period_field(target, "report_period", "period", default=""),
        safe_int(_period_field(target, "fiscal_year_end_month", default=12), 12),
    )
    if target_slot == "UNKNOWN":
        return []
    out = [
        p
        for p in periods
        if infer_period_slot(
            _period_field(p, "period_type", "basis", default=""),
            _period_field(p, "report_period", "period", default=""),
            safe_int(_period_field(p, "fiscal_year_end_month", default=12), 12),
        )
        == target_slot
    ]
    return sorted(
        out,
        key=lambda p: period_sort_key(_period_field(p, "report_period", "period", default="")),
    )


def select_prior_fy_period(periods: Sequence[Any], latest: Any) -> Any | None:
    """Return the latest full-year period strictly preceding ``latest`` (beginning-of-year balance sheet)."""
    latest_key = period_sort_key(_period_field(latest, "report_period", "period", default=""))
    if not latest_key:
        return None
    annuals = select_annual_periods(periods)
    prior = [
        p
        for p in annuals
        if period_sort_key(_period_field(p, "report_period", "period", default="")) < latest_key
    ]
    return prior[-1] if prior else None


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
    separators: tuple[str, str] | None = None,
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
        separators=separators,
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

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def shanghai_today() -> date:
    """Return today's calendar date in Asia/Shanghai (UTC+8)."""
    return datetime.now(SHANGHAI_TZ).date()


def shanghai_today_iso() -> str:
    """Return today's calendar date in Asia/Shanghai as ``YYYY-MM-DD``."""
    return shanghai_today().isoformat()


def parse_iso_date(value: Any, default: date | None = None) -> date | None:
    """Safely parse a date/datetime or ISO/YYYYMMDD string into ``datetime.date``; returns ``default`` on invalid input."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "nat", "null"}:
        return default
    head = s[:10]
    try:
        return date.fromisoformat(head)
    except ValueError:
        digits = "".join(ch for ch in head if ch.isdigit())
        if len(digits) == 8:
            try:
                return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
            except ValueError:
                return default
        return default


def safe_parse_iso_date(value: Any) -> date | None:
    """Safely parse an ISO-like date/datetime value into a ``date`` or ``None``."""
    return parse_iso_date(value)


def require_iso_date(value: Any, *, field_name: str = "date") -> date:
    """Parse ``value`` as a valid ``datetime.date`` or raise ``ValueError`` with context."""
    parsed = parse_iso_date(value)
    if parsed is None:
        raise ValueError(f"Invalid {field_name}: {value!r}")
    return parsed
