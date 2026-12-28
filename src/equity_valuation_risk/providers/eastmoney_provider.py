"""Free EastMoney fallback provider with companyType routing, PIT filtering, restricted release & ST support."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import infer_period_slot, parse_iso_date, require_iso_date

import math
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from equity_valuation_risk.common.numerics import safe_float
from equity_valuation_risk.core.ledger import is_pit_available

from .cache import RateLimiter, TTLCache
from .lixinger_provider import next_trading_day_open
from .protocol import (
    format_report_period,
    infer_archetype,
    normalize_audit_opinion,
    normalize_cn_symbol,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EMWEB_SURVEY_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax"
EMWEB_CAPITAL_URL = "https://emweb.securities.eastmoney.com/PC_HSF10/CapitalStockStructure/PageAjax"
EMWEB_FINANCE_BASE = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis"
GTIMG_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
PUSH2_QUOTE_URL = "https://push2.eastmoney.com/api/qt/stock/get"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q={code}"
SINA_QUOTE_URL = "https://hq.sinajs.cn/list={code}"
SINA_F10_URL = (
    "https://money.finance.sina.com.cn/corp/go.php/{endpoint}/displaytype/4/stockid/{code}/ctrl/all.phtml"
)
SINA_REFERER = "https://finance.sina.com.cn/"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_NO_SCALE_TOKENS = ("每股", "元/股", "比例", "率")


def _market_prefix(code: str, exchange: str = "") -> str:
    if exchange:
        return exchange.lower()
    if code.startswith(("6", "900")):
        return "sh"
    if code.startswith(("8", "4", "92")):
        return "bj"
    return "sz"


def _statutory_filing_deadline(period_end: str) -> str:
    if len(period_end) < 10:
        return ""
    year_s, md = period_end[:4], period_end[5:10]
    if not year_s.isdigit():
        return ""
    year = int(year_s)
    if md == "03-31":
        return f"{year}-04-30"
    if md == "06-30":
        return f"{year}-08-31"
    if md == "09-30":
        return f"{year}-10-31"
    if md == "12-31":
        return f"{year + 1}-04-30"
    return ""

# EastMoney emweb companyType codes -> canonical fs_type
COMPANY_TYPE_TO_FS_TYPE: dict[str, str] = {
    "3": "bank",
    "2": "insurance",
    "1": "securities",
    "4": "non_financial",
}

_CN_ST_NAME_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val in ("", "-", "--"):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _f0(val: float | None) -> float:
    return float(val) if val is not None else 0.0


def _is_st_name(name: str) -> bool:
    raw = str(name or "").strip()
    compact = raw.upper().replace(" ", "")
    return bool(_CN_ST_NAME_RE.search(raw)) or "*ST" in compact or "退" in compact


class EastMoneyProvider:
    """Free EastMoney fallback provider implementing ``DataProvider``.

    Returns canonical ledger dicts compatible with ``CanonicalFinancialLedger.from_dict``.
    """

    def __init__(
        self,
        *,
        cache: TTLCache | None = None,
        rate_limiter: RateLimiter | None = None,
        get_json_fn: Callable[[str, dict[str, Any] | None], Any] | None = None,
        get_text_fn: Callable[[str, dict[str, str] | None], str] | None = None,
        strict_next_day_pit: bool = False,
        timeout: float = 12.0,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.cache = cache or TTLCache(":memory:")
        self.rate_limiter = rate_limiter or RateLimiter(calls_per_second=3.0)
        self.strict_next_day_pit = strict_next_day_pit
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.user_agent = user_agent
        self._custom_get_json_fn = get_json_fn
        self._custom_get_text_fn = get_text_fn

    @property
    def is_available(self) -> bool:
        return True

    def _http_get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        if self._custom_get_json_fn is not None:
            return self._custom_get_json_fn(url, params)

        last_err: Exception | None = None
        headers = {"User-Agent": self.user_agent}
        with requests.Session() as sess:
            sess.headers.update(headers)
            for attempt in range(self.retries):
                try:
                    resp = sess.get(url, params=params, timeout=self.timeout)
                    resp.raise_for_status()
                    return resp.json()
                except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                    last_err = exc
                    if attempt < self.retries - 1:
                        time.sleep(0.4 * (attempt + 1))
        raise RuntimeError(f"EastMoney GET {url} failed after {self.retries} retries: {last_err}")

    def _get_cached_json(
        self,
        url: str,
        params: dict[str, Any] | None,
        *,
        ttl_seconds: int = 14400,
    ) -> Any:
        cache_key = TTLCache.make_key(f"eastmoney:{url}", params or {})
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        self.rate_limiter.wait()
        data = self._http_get_json(url, params)
        self.cache.set(cache_key, data, ttl_seconds)
        return data

    def _allow_text_fallback(self) -> bool:
        return self._custom_get_text_fn is not None or self._custom_get_json_fn is None

    def _http_get_text(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        encoding: str = "gbk",
    ) -> str:
        if self._custom_get_text_fn is not None:
            return self._custom_get_text_fn(url, headers)
        last_err: Exception | None = None
        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)
        with requests.Session() as sess:
            sess.headers.update(req_headers)
            for attempt in range(self.retries):
                try:
                    resp = sess.get(url, timeout=self.timeout)
                    resp.raise_for_status()
                    return resp.content.decode(encoding, errors="ignore")
                except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
                    last_err = exc
                    if attempt < self.retries - 1:
                        time.sleep(0.3 * (attempt + 1))
        raise RuntimeError(f"GET {url} failed after {self.retries} retries: {last_err}")

    def _get_cached_text(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        encoding: str = "gbk",
        ttl_seconds: int = 1800,
    ) -> str:
        cache_key = TTLCache.make_key(f"text:{url}", headers or {})
        cached = self.cache.get(cache_key)
        if isinstance(cached, str):
            return cached
        self.rate_limiter.wait()
        body = self._http_get_text(url, headers, encoding=encoding)
        self.cache.set(cache_key, body, ttl_seconds)
        return body

    def _fetch_tencent_quote(
        self,
        code: str,
        exchange: str,
        warnings: list[str],
    ) -> dict[str, Any]:
        prefix = _market_prefix(code, exchange)
        url = TENCENT_QUOTE_URL.format(code=f"{prefix}{code}")
        try:
            body = self._get_cached_text(url, encoding="gbk", ttl_seconds=1800)
            if '"' not in body:
                return {}
            parts = body.split('"')[1].split("~")
            if len(parts) < 47:
                return {}
            price = _to_float(parts[3]) or 0.0
            if price <= 0.0:
                return {}
            circ_yi = _to_float(parts[44])
            total_yi = _to_float(parts[45])
            market_cap = round(total_yi * 1e8, 2) if total_yi and total_yi > 0.0 else 0.0
            float_market_cap = round(circ_yi * 1e8, 2) if circ_yi and circ_yi > 0.0 else 0.0
            shares_outstanding = round(market_cap / price, 2) if market_cap > 0.0 else 0.0
            return {
                "price": price,
                "shares_outstanding": shares_outstanding,
                "market_cap": market_cap,
                "float_market_cap": float_market_cap,
                "pe_ttm": _to_float(parts[39]),
                "pb": _to_float(parts[46]),
                "name": str(parts[1] or "").strip(),
                "quote_source": "tencent",
            }
        except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
            warnings.append(f"tencent:qt quote failed: {exc}")
            return {}

    def _fetch_sina_quote(
        self,
        code: str,
        exchange: str,
        warnings: list[str],
    ) -> dict[str, Any]:
        prefix = _market_prefix(code, exchange)
        url = SINA_QUOTE_URL.format(code=f"{prefix}{code}")
        try:
            body = self._get_cached_text(
                url, headers={"Referer": SINA_REFERER}, encoding="gbk", ttl_seconds=1800
            )
            if '"' not in body:
                return {}
            parts = body.split('"')[1].split(",")
            if len(parts) < 4:
                return {}
            price = _to_float(parts[3]) or 0.0
            if price <= 0.0:
                return {}
            return {
                "price": price,
                "shares_outstanding": 0.0,
                "market_cap": 0.0,
                "float_market_cap": 0.0,
                "pe_ttm": None,
                "pb": None,
                "name": str(parts[0] or "").strip(),
                "quote_source": "sina",
            }
        except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
            warnings.append(f"sina:hq quote failed: {exc}")
            return {}

    def _fetch_sina_f10_rows(
        self,
        code: str,
        endpoint: str,
        field_map: dict[str, tuple[str, ...]],
        lookback_quarters: int,
        warnings: list[str],
    ) -> list[dict[str, Any]]:
        url = SINA_F10_URL.format(endpoint=endpoint, code=code)
        try:
            body = self._get_cached_text(
                url, headers={"Referer": SINA_REFERER}, encoding="gbk", ttl_seconds=43200
            )
        except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
            warnings.append(f"sina:{endpoint} failed: {exc}")
            return []
        lines = [line.split("\t") for line in body.splitlines() if line.strip()]
        if not lines:
            return []
        header = lines[0]
        dates: list[tuple[int, str]] = []
        for idx in range(1, len(header)):
            raw_d = header[idx].strip().replace("-", "")
            if len(raw_d) == 8 and raw_d.isdigit():
                dates.append((idx, f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"))
        dates = dates[:lookback_quarters]
        unit_scale = 1.0
        if len(lines) > 1 and lines[1][0].strip() == "单位" and len(lines[1]) > 1:
            unit_txt = lines[1][1]
            if "亿元" in unit_txt:
                unit_scale = 1e8
            elif "万元" in unit_txt:
                unit_scale = 1e4
            elif "千元" in unit_txt:
                unit_scale = 1e3
        table: dict[str, list[str]] = {}
        for row in lines[1:]:
            lbl = row[0].strip()
            if lbl and lbl not in table:
                table[lbl] = row
        out: list[dict[str, Any]] = []
        for col_idx, dt_str in dates:
            rec: dict[str, Any] = {
                "REPORT_DATE": dt_str,
                "NOTICE_DATE": _statutory_filing_deadline(dt_str),
                "_pit_notice_date_estimated": True,
            }
            for em_col, sina_labels in field_map.items():
                for lbl in sina_labels:
                    r = table.get(lbl)
                    if r is not None and col_idx < len(r):
                        v = _to_float(r[col_idx].replace(",", ""))
                        if v is not None:
                            scale = 1.0 if any(tok in lbl for tok in _NO_SCALE_TOKENS) else unit_scale
                            rec[em_col] = v * scale
                            break
            out.append(rec)
        return out

    def _fetch_company_survey(self, em_code: str, warnings: list[str]) -> dict[str, Any]:
        try:
            res = self._get_cached_json(EMWEB_SURVEY_URL, {"code": em_code}, ttl_seconds=43200)
            raw_jbzl = res.get("jbzl") if isinstance(res, dict) else None
            if isinstance(raw_jbzl, list) and raw_jbzl and isinstance(raw_jbzl[0], dict):
                return raw_jbzl[0]
            return raw_jbzl if isinstance(raw_jbzl, dict) else {}
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:CompanySurvey failed: {exc}")
            return {}

    def _fallback_quote_snapshot(
        self,
        code: str,
        exchange: str,
        warnings: list[str],
    ) -> dict[str, Any]:
        if not self._allow_text_fallback():
            return {}
        q = self._fetch_tencent_quote(code, exchange, warnings)
        if q.get("price", 0.0) > 0.0:
            return q
        return self._fetch_sina_quote(code, exchange, warnings)

    def _fetch_quote_snapshot(
        self,
        code: str,
        exchange: str,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Fetch live price, share count, market cap, and valuation multiples from EastMoney push2."""
        mkt = "1" if exchange.upper() == "SH" else "0"
        secid = f"{mkt}.{code}"
        try:
            res = self._get_cached_json(
                PUSH2_QUOTE_URL,
                {
                    "secid": secid,
                    "fields": "f43,f57,f58,f84,f85,f116,f117,f162,f167,f170",
                },
                ttl_seconds=1800,
            )
            data = res.get("data") if isinstance(res, dict) else None
            if not isinstance(data, dict):
                return self._fallback_quote_snapshot(code, exchange, warnings)
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:push2 quote failed: {exc}")
            return self._fallback_quote_snapshot(code, exchange, warnings)

        raw_price = _to_float(data.get("f43"))
        price = round(raw_price / 100.0, 4) if raw_price is not None and raw_price > 0.0 else 0.0

        raw_shares = _to_float(data.get("f84"))
        shares_outstanding = raw_shares if raw_shares is not None and raw_shares > 0.0 else 0.0

        raw_mcap = _to_float(data.get("f116"))
        if raw_mcap is not None and raw_mcap > 0.0:
            market_cap = raw_mcap
        elif price > 0.0 and shares_outstanding > 0.0:
            market_cap = round(price * shares_outstanding, 2)
        else:
            market_cap = 0.0

        if shares_outstanding <= 0.0 and price > 0.0 and market_cap > 0.0:
            shares_outstanding = round(market_cap / price, 2)

        raw_fmcap = _to_float(data.get("f117"))
        float_market_cap = raw_fmcap if raw_fmcap is not None and raw_fmcap > 0.0 else 0.0

        raw_pe = _to_float(data.get("f162"))
        pe_ttm = round(raw_pe / 100.0, 4) if raw_pe is not None else None

        raw_pb = _to_float(data.get("f167"))
        pb = round(raw_pb / 100.0, 4) if raw_pb is not None else None

        quote_name = str(data.get("f58") or "").strip()
        if price > 0.0:
            return {
                "price": price,
                "shares_outstanding": shares_outstanding,
                "market_cap": market_cap,
                "float_market_cap": float_market_cap,
                "pe_ttm": pe_ttm,
                "pb": pb,
                "name": quote_name,
                "quote_source": "eastmoney_push2",
            }
        return self._fallback_quote_snapshot(code, exchange, warnings)

    def _fetch_total_shares_fallback(
        self,
        em_code: str,
        as_of_date: str,
        pit_merged_rows: list[dict[str, Any]],
        warnings: list[str],
    ) -> float:
        """Fallback PIT total shares via emweb CapitalStockStructure or BS SHARE_CAPITAL."""
        try:
            res = self._get_cached_json(
                EMWEB_CAPITAL_URL,
                {"code": em_code},
                ttl_seconds=43200,
            )
            rows = res.get("gbgc") if isinstance(res, dict) else None
            if isinstance(rows, list):
                best_dt = ""
                best_shares = 0.0
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    end_dt = str(row.get("END_DATE") or "")[:10]
                    if end_dt and end_dt > as_of_date:
                        continue
                    sh = _to_float(row.get("TOTAL_SHARES"))
                    if sh is not None and sh > 0.0 and end_dt >= best_dt:
                        best_dt = end_dt
                        best_shares = sh
                if best_shares > 0.0:
                    return best_shares
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:CapitalStockStructure failed: {exc}")

        for row in reversed(pit_merged_rows):
            sh = _to_float(row.get("SHARE_CAPITAL"))
            if sh is not None and sh > 0.0:
                return sh
        return 0.0

    def _fetch_pit_close_price_fallback(
        self,
        secucode: str,
        as_of_date: str,
        warnings: list[str],
    ) -> float:
        """Fallback PIT close price on or before ``as_of_date`` via Tencent daily kline."""
        code, _, exch = secucode.partition(".")
        prefix = "sh" if exch.upper() == "SH" else ("bj" if exch.upper() == "BJ" else "sz")
        try:
            start_dt = (require_iso_date(as_of_date, field_name='as_of') - timedelta(days=20)).isoformat()
            res = self._get_cached_json(
                GTIMG_KLINE_URL,
                {"param": f"{prefix}{code},day,{start_dt},{as_of_date},15,"},
                ttl_seconds=3600,
            )
            data_root = res.get("data") if isinstance(res, dict) else None
            sym_node = data_root.get(f"{prefix}{code}") if isinstance(data_root, dict) else None
            bars = sym_node.get("day") if isinstance(sym_node, dict) else None
            if isinstance(bars, list):
                best_dt = ""
                best_px = 0.0
                for bar in bars:
                    if not isinstance(bar, list) or len(bar) < 3:
                        continue
                    b_dt = str(bar[0] or "")[:10]
                    if not b_dt or b_dt > as_of_date:
                        continue
                    px = _to_float(bar[2])
                    if px is not None and px > 0.0 and b_dt >= best_dt:
                        best_dt = b_dt
                        best_px = px
                if best_px > 0.0:
                    return best_px
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:gtimg_kline failed: {exc}")
        return 0.0

    def _fetch_datacenter_report(
        self,
        report_name: str,
        secucode: str,
        page_size: int,
        warnings: list[str],
    ) -> list[dict[str, Any]]:
        try:
            res = self._get_cached_json(
                DATACENTER_URL,
                {
                    "reportName": report_name,
                    "columns": "ALL",
                    "filter": f'(SECUCODE="{secucode}")',
                    "pageNumber": 1,
                    "pageSize": page_size,
                    "sortTypes": -1,
                    "sortColumns": "REPORT_DATE",
                },
                ttl_seconds=43200,
            )
            data = (res.get("result") or {}).get("data") if isinstance(res, dict) else None
            return data if isinstance(data, list) else []
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:{report_name} failed: {exc}")
            return []

    def _fetch_emweb_by_company_type(
        self,
        em_code: str,
        lookback_quarters: int,
        preferred_types: tuple[str, ...],
        warnings: list[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str | None]:
        for ct in preferred_types:
            try:
                rd = self._get_cached_json(
                    f"{EMWEB_FINANCE_BASE}/zcfzbDateAjaxNew",
                    {"companyType": ct, "reportDateType": "0", "code": em_code},
                    ttl_seconds=43200,
                )
                raw_dates = rd.get("data") if isinstance(rd, dict) else None
                dlist = [
                    str(x["REPORT_DATE"])[:10]
                    for x in (raw_dates if isinstance(raw_dates, list) else [])[:lookback_quarters]
                    if isinstance(x, dict) and x.get("REPORT_DATE")
                ]
                if not dlist:
                    continue
                bs_rows: list[dict[str, Any]] = []
                cf_rows: list[dict[str, Any]] = []
                inc_rows: list[dict[str, Any]] = []
                for idx in range(0, len(dlist), 5):
                    chunk = ",".join(dlist[idx : idx + 5])
                    common_params = {
                        "companyType": ct,
                        "reportDateType": "0",
                        "reportType": "1",
                        "dates": chunk,
                        "code": em_code,
                    }
                    rb = self._get_cached_json(f"{EMWEB_FINANCE_BASE}/zcfzbAjaxNew", common_params, ttl_seconds=43200)
                    rc = self._get_cached_json(f"{EMWEB_FINANCE_BASE}/xjllbAjaxNew", common_params, ttl_seconds=43200)
                    ri = self._get_cached_json(f"{EMWEB_FINANCE_BASE}/lrbAjaxNew", common_params, ttl_seconds=43200)
                    if isinstance(rb, dict) and isinstance(rb.get("data"), list):
                        bs_rows.extend(rb["data"])
                    if isinstance(rc, dict) and isinstance(rc.get("data"), list):
                        cf_rows.extend(rc["data"])
                    if isinstance(ri, dict) and isinstance(ri.get("data"), list):
                        inc_rows.extend(ri["data"])
                if bs_rows or inc_rows or cf_rows:
                    return inc_rows, bs_rows, cf_rows, ct
            except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                warnings.append(f"eastmoney:emweb(companyType={ct}) failed: {exc}")
                continue
        return [], [], [], None

    def _fetch_restricted_releases(
        self,
        code: str,
        as_of_date: str,
        warnings: list[str],
        horizon_days: int = 90,
    ) -> list[dict[str, Any]]:
        """Fetch upcoming restricted share unlock events within [as_of_date, as_of_date + horizon_days]."""
        end_dt = (require_iso_date(as_of_date, field_name='as_of') + timedelta(days=horizon_days)).isoformat()
        try:
            res = self._get_cached_json(
                DATACENTER_URL,
                {
                    "reportName": "RPT_LIFT_STAGE",
                    "columns": "ALL",
                    "filter": f'(SECURITY_CODE="{code}")(FREE_DATE>=\'{as_of_date}\')(FREE_DATE<=\'{end_dt}\')',
                    "pageNumber": 1,
                    "pageSize": 50,
                    "sortTypes": 1,
                    "sortColumns": "FREE_DATE",
                },
                ttl_seconds=43200,
            )
            data = (res.get("result") or {}).get("data") if isinstance(res, dict) else None
            if not isinstance(data, list):
                return []
            out: list[dict[str, Any]] = []
            for r in data:
                if not isinstance(r, dict):
                    continue
                free_date = str(r.get("FREE_DATE") or "")[:10]
                if free_date and as_of_date <= free_date <= end_dt:
                    out.append(
                        {
                            "free_date": free_date,
                            "free_shares": _to_float(r.get("FREE_SHARES")),
                            "free_market_cap": _to_float(r.get("FREE_MARKET_CAP")),
                            "free_ratio": _to_float(r.get("FREE_RATIO")),
                            "share_type": str(r.get("FREE_SHARES_TYPE") or "").strip(),
                        }
                    )
            return out
        except (requests.RequestException, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            warnings.append(f"eastmoney:RPT_LIFT_STAGE failed: {exc}")
            return []

    @staticmethod
    def _preferred_company_types(industry_name: str, name: str) -> tuple[str, ...]:
        text = f"{industry_name} {name}"
        if "银行" in text:
            return ("3", "2", "1", "4")
        if "保险" in text:
            return ("2", "3", "1", "4")
        if "证券" in text or "券商" in text:
            return ("1", "3", "2", "4")
        return ("4", "3", "2", "1")

    def _keep_pit(self, notice_date: str, period_end: str, as_of: str) -> bool:
        """Strictly prioritize NOTICE_DATE over REPORT_DATE for PIT cutoff."""
        pit_dt = notice_date or period_end
        if not pit_dt:
            return False
        if self.strict_next_day_pit:
            try:
                avail = next_trading_day_open(pit_dt)
            except ValueError:
                return False  # Fail-closed on malformed PIT date
            return is_pit_available(avail, str(as_of).strip())
        return is_pit_available(pit_dt, str(as_of).strip())

    def _parse_merged_row(self, row: dict[str, Any]) -> dict[str, Any]:
        period_end = str(row.get("REPORT_DATE") or "")[:10]
        notice_date = str(row.get("NOTICE_DATE") or "")[:10]
        published_date = notice_date or period_end
        try:
            known_at = next_trading_day_open(published_date) if len(published_date) == 10 else ""
        except ValueError:
            known_at = ""

        def _g(*cols: str) -> float | None:
            for c in cols:
                v = _to_float(row.get(c))
                if v is not None:
                    return v
            return None

        monetary_funds = _g("MONETARYFUNDS")
        cash_and_equivalents_end = _g("END_CCE", "CCE_END", "END_CASH")
        restricted_cash_gap = (
            round(monetary_funds - cash_and_equivalents_end, 4)
            if (monetary_funds is not None and cash_and_equivalents_end is not None)
            else None
        )
        restricted_cash_ratio = (
            round(restricted_cash_gap / monetary_funds, 6)
            if (restricted_cash_gap is not None and monetary_funds is not None and monetary_funds > 0)
            else None
        )

        raw_opinion = row.get("OPINION_TYPE") or row.get("AUDIT_OPINION")
        audit_opinion = normalize_audit_opinion(raw_opinion)
        rd_exp = _g("RESEARCH_EXPENSE")
        cap_rd = _g("DEVELOP_EXPENSE")

        return {
            # CanonicalFinancialLedger / FinancialPeriod fields
            "report_period": period_end,
            "period_type": (
                _pt if (_pt := infer_period_slot("", period_end)) != "UNKNOWN" else "FY"
            ),
            "published_date": published_date,
            "known_at": known_at,
            "revenue": _f0(_g("TOTAL_OPERATE_INCOME", "OPERATE_INCOME")),
            "operating_profit": _f0(_g("OPERATE_PROFIT")),
            "net_profit_parent": _f0(_g("PARENT_NETPROFIT", "NETPROFIT")),
            "deducted_net_profit": _f0(_g("DEDUCT_PARENT_NETPROFIT")),
            "ocf": _f0(_g("NETCASH_OPERATE")),
            "capex": abs(_f0(_g("CONSTRUCT_LONG_ASSET"))),
            "da": _f0(_g("FA_IR_DEPR")),
            "monetary_funds": _f0(monetary_funds),
            "cash_and_equivalents_end": _f0(cash_and_equivalents_end),
            "interest_income": abs(_f0(_g("FE_INTEREST_INCOME"))),
            "interest_expense": abs(_f0(_g("FE_INTEREST_EXPENSE"))),
            "short_term_debt": _f0(_g("SHORT_LOAN")),
            "noncurrent_liab_1y": _f0(_g("NONCURRENT_LIAB_1YEAR")),
            "long_term_debt": _f0(_g("LONG_LOAN")),
            "bonds_payable": _f0(_g("BOND_PAYABLE")),
            "lease_liabilities": _f0(_g("LEASE_LIAB")),
            "perpetual_bonds": _f0(_g("OTHER_EQUITY_TOOL_PB", "PERPETUAL_BOND")),
            "accounts_receivable": _f0(_g("ACCOUNTS_RECE", "NOTE_ACCOUNTS_RECE")),
            "other_receivables": _f0(_g("TOTAL_OTHER_RECE", "OTHER_RECE")),
            "inventory": _f0(_g("INVENTORY")),
            "goodwill": _f0(_g("GOODWILL")),
            "total_assets": _f0(_g("TOTAL_ASSETS")),
            "total_liabilities": _f0(_g("TOTAL_LIABILITIES")),
            "parent_equity": _f0(_g("TOTAL_PARENT_EQUITY", "TOTAL_EQUITY")),
            "capitalized_rd": _f0(cap_rd),
            "total_rd": _f0(rd_exp) + _f0(cap_rd),
            "audit_opinion": audit_opinion,
            "restatement_net_profit_diff": 0.0,
            "restatement_equity_diff": 0.0,
            "restatement_reason": "",
            # Extended diagnostic metadata
            "period_end": period_end,
            "report_period_label": format_report_period(period_end),
            "raw_audit_opinion": str(raw_opinion).strip() if raw_opinion else None,
            "cost_of_revenue": _g("OPERATE_COST", "TOTAL_OPERATE_COST"),
            "net_income": _g("NETPROFIT"),
            "income_tax": _g("INCOME_TAX"),
            "total_equity": _g("TOTAL_EQUITY"),
            "minority_interest": _g("MINORITY_EQUITY"),
            "accounts_payable": _g("ACCOUNTS_PAYABLE", "NOTE_ACCOUNTS_PAYABLE"),
            "long_term_equity_investment": _g("LONG_EQUITY_INVEST"),
            "restricted_cash_gap": restricted_cash_gap,
            "restricted_cash_ratio": restricted_cash_ratio,
        }

    def fetch_ledger(
        self,
        symbol: str,
        as_of: str,
        lookback_years: int = 5,
    ) -> dict[str, Any]:
        """Fetch a PIT-safe canonical financial ledger from EastMoney free endpoints."""
        code, secucode, em_code = normalize_cn_symbol(symbol)
        as_of_date = str(as_of).strip()[:10]
        as_of_dt = require_iso_date(as_of_date, field_name='as_of')
        lookback_quarters = max(8, min(32, lookback_years * 4 + 4))
        warnings: list[str] = []

        # 1. Company survey (name, industry, ST status)
        survey = self._fetch_company_survey(em_code, warnings)
        name = str(survey.get("SECURITY_NAME_ABBR") or "").strip()
        industry_name = str(survey.get("EM2016") or survey.get("INDUSTRYCSRC1") or "").strip()

        # 2. Financial statements: datacenter-web first, then emweb companyType routing
        inc_list = self._fetch_datacenter_report("RPT_F10_FINANCE_GINCOME", secucode, lookback_quarters, warnings)
        bs_list = self._fetch_datacenter_report("RPT_F10_FINANCE_GBALANCE", secucode, lookback_quarters, warnings)
        cf_list = self._fetch_datacenter_report("RPT_F10_FINANCE_GCASHFLOW", secucode, lookback_quarters, warnings)

        fs_type = "non_financial"
        routed_company_type: str | None = None
        if not bs_list or not cf_list:
            pref = self._preferred_company_types(industry_name, name)
            em_inc, em_bs, em_cf, ct = self._fetch_emweb_by_company_type(
                em_code, lookback_quarters, pref, warnings
            )
            if em_bs or em_cf or em_inc:
                bs_list = em_bs or bs_list
                cf_list = em_cf or cf_list
                if not inc_list and em_inc:
                    inc_list = em_inc
                routed_company_type = ct
                if ct in COMPANY_TYPE_TO_FS_TYPE:
                    fs_type = COMPANY_TYPE_TO_FS_TYPE[ct]

        data_sources: list[str] = ["eastmoney"]
        used_sina_f10 = False
        if (not inc_list or not bs_list or not cf_list) and self._allow_text_fallback():
            if not inc_list:
                inc_list = self._fetch_sina_f10_rows(
                    code,
                    "vDOWN_ProfitStatement",
                    {
                        "TOTAL_OPERATE_INCOME": ("一、营业总收入", "营业收入"),
                        "OPERATE_COST": ("营业成本",),
                        "OPERATE_PROFIT": ("三、营业利润",),
                        "NETPROFIT": ("五、净利润", "净利润"),
                        "PARENT_NETPROFIT": ("归属于母公司所有者的净利润",),
                        "RESEARCH_EXPENSE": ("研发费用",),
                        "INCOME_TAX": ("减:所得税费用", "所得税费用"),
                    },
                    lookback_quarters,
                    warnings,
                )
                used_sina_f10 = used_sina_f10 or bool(inc_list)
            if not bs_list:
                bs_list = self._fetch_sina_f10_rows(
                    code,
                    "vDOWN_BalanceSheet",
                    {
                        "MONETARYFUNDS": ("货币资金",),
                        "ACCOUNTS_RECE": ("应收账款", "应收票据及应收账款"),
                        "TOTAL_OTHER_RECE": ("其他应收款(合计)", "其他应收款"),
                        "INVENTORY": ("存货",),
                        "GOODWILL": ("商誉",),
                        "TOTAL_ASSETS": ("资产总计",),
                        "SHORT_LOAN": ("短期借款",),
                        "NONCURRENT_LIAB_1YEAR": ("一年内到期的非流动负债",),
                        "LONG_LOAN": ("长期借款",),
                        "BOND_PAYABLE": ("应付债券",),
                        "LEASE_LIAB": ("租赁负债",),
                        "TOTAL_LIABILITIES": ("负债合计",),
                        "TOTAL_PARENT_EQUITY": ("归属于母公司股东权益合计", "归属于母公司所有者权益合计"),
                        "TOTAL_EQUITY": ("所有者权益(或股东权益)合计", "股东权益合计"),
                    },
                    lookback_quarters,
                    warnings,
                )
                used_sina_f10 = used_sina_f10 or bool(bs_list)
            if not cf_list:
                cf_list = self._fetch_sina_f10_rows(
                    code,
                    "vDOWN_CashFlow",
                    {
                        "NETCASH_OPERATE": ("经营活动产生的现金流量净额",),
                        "CONSTRUCT_LONG_ASSET": ("购建固定资产、无形资产和其他长期资产所支付的现金",),
                        "END_CCE": ("六、期末现金及现金等价物余额", "期末现金及现金等价物余额"),
                        "FA_IR_DEPR": ("固定资产折旧、油气资产折耗、生产性物资折旧", "固定资产折旧"),
                    },
                    lookback_quarters,
                    warnings,
                )
                used_sina_f10 = used_sina_f10 or bool(cf_list)
            if used_sina_f10:
                data_sources.append("sina_f10")

        # Merge statements by REPORT_DATE, sorting by NOTICE_DATE ascending so latest restatement wins
        by_dt: dict[str, dict[str, Any]] = {}
        for src in (inc_list, bs_list, cf_list):
            valid_rows = [r for r in src if isinstance(r, dict)]
            valid_rows.sort(
                key=lambda r: (
                    str(r.get("REPORT_DATE") or "")[:10],
                    str(r.get("NOTICE_DATE") or "")[:10],
                )
            )
            for row in valid_rows:
                dt = str(row.get("REPORT_DATE") or "")[:10]
                if len(dt) < 10:
                    continue
                row_notice = str(row.get("NOTICE_DATE") or "")[:10]
                if not self._keep_pit(row_notice, dt, str(as_of).strip()):
                    continue
                if not name and row.get("SECURITY_NAME_ABBR"):
                    name = str(row["SECURITY_NAME_ABBR"]).strip()
                merged = by_dt.setdefault(dt, {"REPORT_DATE": dt})
                for k, v in row.items():
                    if v is None:
                        continue
                    if k == "NOTICE_DATE":
                        new_nd = str(v)[:10]
                        old_nd = str(merged.get("NOTICE_DATE") or "")[:10]
                        if not old_nd or new_nd > old_nd:
                            merged[k] = v
                    else:
                        merged[k] = v

        # Strict PIT filtering prioritizing NOTICE_DATE over REPORT_DATE
        periods: list[dict[str, Any]] = []
        pit_merged_rows: list[dict[str, Any]] = []
        for dt in sorted(by_dt.keys()):
            merged = by_dt[dt]
            notice_date = str(merged.get("NOTICE_DATE") or "")[:10]
            if not self._keep_pit(notice_date, dt, str(as_of).strip()):
                continue
            pit_merged_rows.append(merged)
            periods.append(self._parse_merged_row(merged))

        # 3. Restricted releases & ST status
        restricted_releases = self._fetch_restricted_releases(code, as_of_date, warnings)
        is_st = _is_st_name(name) or bool(survey.get("IS_ST"))
        archetype = infer_archetype(fs_type, industry_name, name)

        unlock_30d_pct = 0.0
        unlock_90d_pct = 0.0
        for rel in restricted_releases:
            ratio = _to_float(rel.get("free_ratio")) or 0.0
            pct = ratio * 100.0 if ratio <= 1.0 else ratio
            free_dt = parse_iso_date(rel.get("free_date"))
            if free_dt is None:
                continue
            days_until = (free_dt - as_of_dt).days
            if 0 <= days_until <= 90:
                unlock_90d_pct += pct
            if 0 <= days_until <= 30:
                unlock_30d_pct += pct

        governance = {
            "lockup_unlock_30d_pct": round(unlock_30d_pct, 4),
            "lockup_unlock_90d_pct": round(unlock_90d_pct, 4),
            "is_st": is_st,
            "delist_risk_flags": ["ST_DESIGNATED"] if is_st else [],
        }

        exchange = secucode.split(".")[-1] if "." in secucode else ""
        shanghai_today = datetime.now(_SHANGHAI_TZ).date()
        quote: dict[str, Any] = {}
        price = 0.0
        shares_outstanding = 0.0
        market_cap = 0.0
        is_historical_pit = as_of_dt < shanghai_today
        used_live_quote_price = False
        if is_historical_pit:
            # Historical PIT mode: prefer dated PIT close price & shares before live quote
            price = self._fetch_pit_close_price_fallback(secucode, as_of_date, warnings)
            shares_outstanding = self._fetch_total_shares_fallback(
                em_code, as_of_date, pit_merged_rows, warnings
            )
            if price <= 0.0 or shares_outstanding <= 0.0 or not name:
                quote = self._fetch_quote_snapshot(code, exchange, warnings)
                if not name and quote.get("name"):
                    name = str(quote["name"])
                if price <= 0.0:
                    q_price = safe_float(quote.get("price"), 0.0)
                    if q_price > 0.0:
                        price = q_price
                        used_live_quote_price = True
                        if as_of_dt < shanghai_today - timedelta(days=7):
                            warnings.append(
                                "eastmoney:push2 quote reflects latest market snapshot rather than historical as_of price"
                            )
                if shares_outstanding <= 0.0:
                    q_shares = safe_float(quote.get("shares_outstanding"), 0.0)
                    if q_shares > 0.0:
                        shares_outstanding = q_shares
                        if used_live_quote_price and as_of_dt >= shanghai_today - timedelta(days=7):
                            market_cap = safe_float(quote.get("market_cap"), 0.0)
        else:
            quote = self._fetch_quote_snapshot(code, exchange, warnings)
            if not name and quote.get("name"):
                name = str(quote["name"])
            price = safe_float(quote.get("price"), 0.0)
            shares_outstanding = safe_float(quote.get("shares_outstanding"), 0.0)
            market_cap = safe_float(quote.get("market_cap"), 0.0)
            if shares_outstanding <= 0.0:
                shares_outstanding = self._fetch_total_shares_fallback(
                    em_code, as_of_date, pit_merged_rows, warnings
                )
            if price <= 0.0:
                price = self._fetch_pit_close_price_fallback(secucode, as_of_date, warnings)
        if market_cap <= 0.0 and price > 0.0 and shares_outstanding > 0.0:
            market_cap = round(price * shares_outstanding, 2)

        allow_live_multiples = (not is_historical_pit) or (
            used_live_quote_price and as_of_dt >= shanghai_today - timedelta(days=7)
        )
        market_data = {
            "as_of": as_of_date,
            "price": price,
            "shares_outstanding": shares_outstanding,
            "market_cap": market_cap,
            "float_market_cap": quote.get("float_market_cap", 0.0) if allow_live_multiples else 0.0,
            "pe_ttm": quote.get("pe_ttm") if allow_live_multiples else None,
            "pb": quote.get("pb") if allow_live_multiples else None,
            "sw_l3_industry": industry_name,
        }

        if quote.get("quote_source") and quote.get("quote_source") != "eastmoney_push2":
            data_sources.append(f"{quote['quote_source']}_quote")

        provenance: dict[str, Any] = {
            "provider": "eastmoney",
            "company_type": routed_company_type,
            "quote_source": quote.get("quote_source"),
            "as_of": as_of_date,
            "pit_enforced": True,
            "strict_next_day_pit": self.strict_next_day_pit,
            "warnings": warnings,
        }
        if used_sina_f10:
            provenance["pit_notice_date_estimated"] = True

        return {
            # CanonicalFinancialLedger.from_dict top-level contract
            "instrument_id": f"CN:{code}",
            "symbol": secucode,
            "name": name or code,
            "market": "CN",
            "as_of": as_of_date,
            "archetype": archetype,
            "periods": periods,
            "governance": governance,
            "market_data": market_data,
            "data_sources": data_sources,
            # Extended provider metadata
            "code": code,
            "provider": "eastmoney",
            "fs_type": fs_type,
            "profile": survey,
            "restricted_releases": restricted_releases,
            "provenance": provenance,
        }
