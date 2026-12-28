#!/usr/bin/env python3
"""
Free EastMoney Global Adapter (v10) for Hong Kong (HK) & US (US) Equities.

Zero-token production adapter powered by free EastMoney APIs (with Tencent quote fallback):
- Spot quotes, market cap, shares, PE_TTM, PB, industry via `push2.eastmoney.com/api/qt/stock/get`
- Automatic US exchange secid resolution (NASDAQ 105 / NYSE 106 / AMEX 107) via `searchapi.eastmoney.com`
- HK annual financial statements via `RPT_HKF10_FN_MAININDICATOR` + `RPT_HKF10_FN_INCOME_PC` /
  `RPT_HKF10_FN_BALANCE_PC` / `RPT_HKF10_FN_CASHFLOW_PC`
- US annual financial statements via `RPT_USF10_FN_GMAININDICATOR` + `RPT_USF10_FN_INCOME` /
  `RPT_USF10_FN_BALANCE` / `RPT_USSK_FN_CASHFLOW`
- Live FX conversion (`report_currency` -> `trading_currency`, e.g., CNY -> HKD for HK-listed firms
  and CNY -> USD for US-listed ADRs like BABA) via EastMoney live FX quotes (`133.USDCNH`, `133.HKDCNH`, `119.USDHKD`)
- Live 10Y US Treasury yield (`171.US10Y`) for US/HK risk-free rate
- 5Y monthly historical prices (`push2his.eastmoney.com/api/qt/stock/kline/get`) & valuation percentile bands
- Lightweight HK/US universe fetcher (`fetch_universe`) for batch scanning & peer comps
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today, shanghai_today_iso
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Tuple

import requests

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)

_EASTMONEY_DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EASTMONEY_PUSH2_GET_URL = "https://push2.eastmoney.com/api/qt/stock/get"
_EASTMONEY_PUSH2_CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
_EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_EASTMONEY_SEARCH_URL = "https://searchapi.eastmoney.com/api/suggest/get"

# Module-level concurrency limiter for push2.eastmoney.com to mitigate HTTP 502 rate-limiting
_PUSH2_SEMAPHORE = threading.Semaphore(6)
_PEER_POOL_LOCK = threading.Lock()

# Conservative fallback FX rates if live FX endpoint is temporarily unreachable
_DEFAULT_FX_RATES: Dict[str, float] = {
    "USD_CNY": 7.10,
    "HKD_CNY": 0.91,
    "USD_HKD": 7.80,
    "EUR_USD": 1.08,
    "GBP_USD": 1.27,
    "USD_JPY": 153.8,
    "USD_TWD": 32.26,
    "USD_CAD": 1.408,
    "AUD_USD": 0.65,
    "USD_SGD": 1.351,
    "USD_KRW": 1389.0,
    "DKK_USD": 0.141,
    "CHF_USD": 1.13,
    "SEK_USD": 0.092,
    "NOK_USD": 0.090,
    "BRL_USD": 0.17,
    "INR_USD": 0.0118,
    "ZAR_USD": 0.055,
    "ILS_USD": 0.27,
    "MXN_USD": 0.050,
    "ARS_USD": 0.00095,
    "CLP_USD": 0.00103,
    "COP_USD": 0.00023,
    "PEN_USD": 0.268,
    "MYR_USD": 0.225,
    "TRY_USD": 0.0285,
    "PHP_USD": 0.0172,
    "KZT_USD": 0.00195,
    "IDR_USD": 0.000062,
    "VND_USD": 0.0000395,
    "PLN_USD": 0.245,
    "THB_USD": 0.029,
    "NZD_USD": 0.585,
}

_CURRENCY_LABEL_MAP: Dict[str, str] = {
    "USD": "USD",
    "美元": "USD",
    "美金": "USD",
    "CNY": "CNY",
    "RMB": "CNY",
    "CNH": "CNY",
    "人民币元": "CNY",
    "人民币": "CNY",
    "HKD": "HKD",
    "港元": "HKD",
    "港币": "HKD",
    "EUR": "EUR",
    "欧元": "EUR",
    "GBP": "GBP",
    "英镑": "GBP",
    "DKK": "DKK",
    "丹麦克朗": "DKK",
    "CHF": "CHF",
    "瑞士法郎": "CHF",
    "瑞郎": "CHF",
    "SEK": "SEK",
    "瑞典克朗": "SEK",
    "NOK": "NOK",
    "挪威克朗": "NOK",
    "JPY": "JPY",
    "日元": "JPY",
    "TWD": "TWD",
    "新台币": "TWD",
    "台币": "TWD",
    "CAD": "CAD",
    "加拿大元": "CAD",
    "加元": "CAD",
    "AUD": "AUD",
    "澳大利亚元": "AUD",
    "澳元": "AUD",
    "SGD": "SGD",
    "新加坡元": "SGD",
    "KRW": "KRW",
    "韩元": "KRW",
    "韩国元": "KRW",
    "BRL": "BRL",
    "巴西雷亚尔": "BRL",
    "雷亚尔": "BRL",
    "INR": "INR",
    "印度卢比": "INR",
    "卢比": "INR",
    "ZAR": "ZAR",
    "南非兰特": "ZAR",
    "兰特": "ZAR",
    "ILS": "ILS",
    "以色列新谢克尔": "ILS",
    "新谢克尔": "ILS",
    "谢克尔": "ILS",
    "MXN": "MXN",
    "墨西哥比索": "MXN",
    "ARS": "ARS",
    "阿根廷比索": "ARS",
    "CLP": "CLP",
    "智利比索": "CLP",
    "COP": "COP",
    "哥伦比亚比索": "COP",
    "PEN": "PEN",
    "秘鲁新索尔": "PEN",
    "秘鲁索尔": "PEN",
    "MYR": "MYR",
    "马来西亚林吉特": "MYR",
    "林吉特": "MYR",
    "TRY": "TRY",
    "土耳其里拉": "TRY",
    "PHP": "PHP",
    "菲律宾比索": "PHP",
    "KZT": "KZT",
    "哈萨克斯坦坚戈": "KZT",
    "坚戈": "KZT",
    "IDR": "IDR",
    "印度尼西亚卢比": "IDR",
    "印尼卢比": "IDR",
    "VND": "VND",
    "越南盾": "VND",
    "PLN": "PLN",
    "波兰兹罗提": "PLN",
    "THB": "THB",
    "泰铢": "THB",
    "NZD": "NZD",
    "新西兰元": "NZD",
}


def _to_float(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool) or v == "" or v == "--" or v == "-":
        return None
    try:
        f = float(v)
        return None if (f != f or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def parse_currency_label(raw: Any, default: str = "USD") -> str:
    """Map EastMoney Chinese/ISO currency labels to canonical 3-letter ISO currency code."""
    if raw is None:
        return default
    s = str(raw).strip()
    if not s:
        return default
    upper = s.upper()
    if upper in _CURRENCY_LABEL_MAP:
        return _CURRENCY_LABEL_MAP[upper]
    if s in _CURRENCY_LABEL_MAP:
        return _CURRENCY_LABEL_MAP[s]
    for k, iso in _CURRENCY_LABEL_MAP.items():
        if k in s or k in upper:
            return iso
    return default


def normalize_hk_symbol(symbol: str) -> str:
    """Normalize HK ticker ('700', '00700', '00700.HK', 'hk00700', '116.00700') -> 5-digit '00700'."""
    s = str(symbol).strip().upper()
    if s.startswith("116."):
        s = s[4:]
    if "." in s:
        s = s.split(".")[0]
    if s.startswith("HK"):
        s = s[2:]
    s = s.strip()
    if s.isdigit():
        return s.zfill(5)
    return s


def normalize_us_symbol(symbol: str) -> str:
    """Normalize US ticker ('aapl', 'AAPL.US', 'AAPL.O', '105.AAPL', 'BRK.B', 'BRK-B') -> EastMoney ticker."""
    s = str(symbol).strip().upper()
    if s.startswith(("105.", "106.", "107.")):
        s = s[4:]
    if s.startswith("US") and len(s) > 2 and "." not in s and not s.isalpha():
        s = s[2:]
    # Strip known exchange suffixes while preserving share-class suffixes like BRK.B -> BRK_B
    for suffix in (".US", ".OQ", ".N", ".O", ".A", ".NYSE", ".NASDAQ", ".AMEX"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    if "-" in s and len(s.split("-")) == 2 and len(s.split("-")[1]) == 1:
        s = s.replace("-", "_")
    if "." in s and len(s.split(".")) == 2 and len(s.split(".")[1]) == 1:
        s = s.replace(".", "_")
    return s.strip()



_US_INDUSTRY_MAP_LOCK = threading.Lock()
_US_INDUSTRY_MAP_DATA: Optional[Dict[str, Any]] = None


def lookup_us_industry(symbol: str) -> Tuple[str, str]:
    """Look up (sector, industry) for a US ticker from the bundled static NASDAQ/GICS map."""
    global _US_INDUSTRY_MAP_DATA
    if _US_INDUSTRY_MAP_DATA is None:
        with _US_INDUSTRY_MAP_LOCK:
            if _US_INDUSTRY_MAP_DATA is None:
                map_path = Path(__file__).with_name("us_industry_map.json")
                try:
                    _US_INDUSTRY_MAP_DATA = json.loads(map_path.read_text(encoding="utf-8"))
                except Exception:
                    _US_INDUSTRY_MAP_DATA = {"sectors": [], "industries": [], "tickers": {}}
    sym = normalize_us_symbol(symbol)
    tickers = _US_INDUSTRY_MAP_DATA.get("tickers") or {}
    pair = tickers.get(sym) or tickers.get(sym.replace("_", ""))
    if not pair or len(pair) < 2:
        return "", ""
    sectors = _US_INDUSTRY_MAP_DATA.get("sectors") or []
    industries = _US_INDUSTRY_MAP_DATA.get("industries") or []
    sec = sectors[pair[0]] if 0 <= pair[0] < len(sectors) else ""
    ind = industries[pair[1]] if 0 <= pair[1] < len(industries) else ""
    return sec, ind


def compute_fx_multiplier(
    report_currency: str,
    trading_currency: str,
    fx_rates: Optional[Dict[str, float]] = None,
) -> float:
    """
    Compute multiplier to convert amounts from `report_currency` to `trading_currency`.
    Example:
      - CNY -> HKD: 1.0 / HKD_CNY (~1.168)
      - CNY -> USD: 1.0 / USD_CNY (~0.149)
      - USD -> HKD: USD_HKD (~7.83)
      - HKD -> USD: 1.0 / USD_HKD (~0.128)
    """
    src = parse_currency_label(report_currency, default="USD")
    dst = parse_currency_label(trading_currency, default="USD")
    if src == dst:
        return 1.0

    rates = dict(_DEFAULT_FX_RATES)
    if fx_rates:
        from equity_valuation_risk.common.numerics import finite_float as _ff_fx

        for _k, _v in fx_rates.items():
            _fv = _ff_fx(_v)
            if _fv is not None and _fv > 0:
                rates[_k] = _fv

    # Convert src -> USD -> dst (with direct HKD/CNY shortcut when available)
    if src == "CNY" and dst == "HKD":
        return round(1.0 / rates["HKD_CNY"], 6)
    if src == "HKD" and dst == "CNY":
        return round(rates["HKD_CNY"], 6)
    if src == "CNY" and dst == "USD":
        return round(1.0 / rates["USD_CNY"], 6)
    if src == "USD" and dst == "CNY":
        return round(rates["USD_CNY"], 6)
    if src == "USD" and dst == "HKD":
        return round(rates["USD_HKD"], 6)
    if src == "HKD" and dst == "USD":
        return round(1.0 / rates["USD_HKD"], 6)

    to_usd = {
        "USD": 1.0,
        "CNY": 1.0 / rates["USD_CNY"],
        "HKD": 1.0 / rates["USD_HKD"],
        "EUR": rates["EUR_USD"],
        "GBP": rates["GBP_USD"],
        "JPY": 1.0 / rates["USD_JPY"],
        "TWD": 1.0 / rates["USD_TWD"],
        "CAD": 1.0 / rates["USD_CAD"],
        "AUD": rates["AUD_USD"],
        "SGD": 1.0 / rates["USD_SGD"],
        "KRW": 1.0 / rates["USD_KRW"],
        "DKK": rates["DKK_USD"],
        "CHF": rates["CHF_USD"],
        "SEK": rates["SEK_USD"],
        "NOK": rates["NOK_USD"],
        "BRL": rates["BRL_USD"],
        "INR": rates["INR_USD"],
        "ZAR": rates["ZAR_USD"],
        "ILS": rates["ILS_USD"],
        "MXN": rates["MXN_USD"],
        "ARS": rates["ARS_USD"],
        "CLP": rates["CLP_USD"],
        "COP": rates["COP_USD"],
        "PEN": rates["PEN_USD"],
        "MYR": rates["MYR_USD"],
        "TRY": rates["TRY_USD"],
        "PHP": rates["PHP_USD"],
        "KZT": rates["KZT_USD"],
        "IDR": rates["IDR_USD"],
        "VND": rates["VND_USD"],
        "PLN": rates["PLN_USD"],
        "THB": rates["THB_USD"],
        "NZD": rates["NZD_USD"],
    }
    if src in to_usd and dst in to_usd:
        return round(to_usd[src] / to_usd[dst], 6)
    return 1.0


def _pick_first(mapping: Dict[str, Optional[float]], keys: Tuple[str, ...]) -> Optional[float]:
    for k in keys:
        v = mapping.get(k)
        if v is not None:
            return v
    return None


def _sum_present(mapping: Dict[str, Optional[float]], keys: Tuple[str, ...]) -> Optional[float]:
    vals: List[float] = []
    for k in keys:
        v = mapping.get(k)
        if v is not None and not isinstance(v, bool) and math.isfinite(float(v)):
            vals.append(float(v))
    return sum(vals) if vals else None


class EastMoneyGlobalAdapter:
    """
    Free EastMoney Global Adapter for HK & US Equities.
    Produces bundles 100% compatible with `data_builder.build_valuation_input()`.
    """

    _cached_fx_date: ClassVar[Optional[str]] = None
    _cached_fx_rates: ClassVar[Optional[Dict[str, float]]] = None
    _cached_rf_date: ClassVar[Optional[str]] = None
    _cached_rf_rate: ClassVar[Optional[float]] = None
    _us_secid_cache: ClassVar[Dict[str, str]] = {}
    _peer_pool_cache: ClassVar[Dict[Tuple[str, str], List[Dict[str, Any]]]] = {}

    def __init__(self, user_agent: str = DEFAULT_USER_AGENT, timeout: int = 12, retries: int = 3):
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = retries

    @property
    def is_available(self) -> bool:
        try:
            import requests as _req  # noqa: F401
            return True
        except ImportError:
            return False

    def _make_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({"User-Agent": self.user_agent})
        return s

    def _get_json(
        self,
        session: requests.Session,
        url: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        is_push2 = ("push2.eastmoney.com" in url) or ("push2his.eastmoney.com" in url)
        last_err: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                if is_push2:
                    with _PUSH2_SEMAPHORE:
                        r = session.get(url, params=params, timeout=self.timeout)
                else:
                    r = session.get(url, params=params, timeout=self.timeout)
                if r.status_code in (429, 502, 503):
                    raise requests.HTTPError(f"HTTP {r.status_code} for {url}", response=r)
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                last_err = exc
                if attempt < self.retries - 1:
                    time.sleep(0.35 * (2 ** attempt))
        raise RuntimeError(f"HTTP GET {url} failed after {self.retries} retries: {last_err}")

    # ------------------------------------------------------------------
    # FX Rates & Risk-Free Rate
    # ------------------------------------------------------------------

    def fetch_fx_rates(self) -> Dict[str, float]:
        """Fetch live FX rates from EastMoney push2 (cached per day)."""
        today_iso = shanghai_today_iso()
        if self._cached_fx_date == today_iso and self._cached_fx_rates is not None:
            return dict(self._cached_fx_rates)

        rates = dict(_DEFAULT_FX_RATES)
        secid_map = {
            "USD_CNY": "133.USDCNH",
            "HKD_CNY": "133.HKDCNH",
            "USD_HKD": "119.USDHKD",
            "EUR_USD": "119.EURUSD",
            "GBP_USD": "119.GBPUSD",
            "USD_JPY": "119.USDJPY",
        }

        def _fetch_one(pair: str, secid: str) -> Tuple[str, Optional[float]]:
            try:
                j = self._get_json(
                    self._make_session(),
                    _EASTMONEY_PUSH2_GET_URL,
                    params={"secid": secid, "fltt": 2, "fields": "f43,f60"},
                )
                d = j.get("data") or {}
                px = _to_float(d.get("f43")) or _to_float(d.get("f60"))
                if px is not None and px > 0:
                    return pair, px
            except Exception:
                pass
            return pair, None

        with ThreadPoolExecutor(max_workers=6) as ex:
            for pair, val in ex.map(lambda kv: _fetch_one(kv[0], kv[1]), secid_map.items()):
                if val is not None:
                    rates[pair] = val

        EastMoneyGlobalAdapter._cached_fx_date = today_iso
        EastMoneyGlobalAdapter._cached_fx_rates = dict(rates)
        return rates

    def fetch_risk_free_rate(self, market: str = "US") -> float:
        """Fetch latest 10Y US Treasury yield (used for US & USD-pegged HK), cached per day."""
        today_iso = shanghai_today_iso()
        if self._cached_rf_date == today_iso and self._cached_rf_rate is not None:
            return self._cached_rf_rate

        rf = 0.042
        try:
            j = self._get_json(
                self._make_session(),
                _EASTMONEY_PUSH2_GET_URL,
                params={"secid": "171.US10Y", "fltt": 2, "fields": "f43,f60"},
            )
            d = j.get("data") or {}
            y = _to_float(d.get("f43")) or _to_float(d.get("f60"))
            if y is not None and 0.5 <= y <= 12.0:
                rf = round(y / 100.0, 6)
        except Exception:
            pass

        EastMoneyGlobalAdapter._cached_rf_date = today_iso
        EastMoneyGlobalAdapter._cached_rf_rate = rf
        return rf

    # ------------------------------------------------------------------
    # Secid Resolution & Quotes
    # ------------------------------------------------------------------

    def resolve_us_secid(self, session: requests.Session, symbol: str) -> str:
        """Resolve US ticker to EastMoney secid ('105.<SYM>' NASDAQ / '106.<SYM>' NYSE / '107.<SYM>' AMEX)."""
        sym = normalize_us_symbol(symbol)
        if sym in self._us_secid_cache:
            return self._us_secid_cache[sym]

        # 1. EastMoney search suggest API
        try:
            j = self._get_json(
                session,
                _EASTMONEY_SEARCH_URL,
                params={
                    "input": sym,
                    "type": 14,
                    "token": "D43BF722C8E33BDC906FB84D85E326E8",
                    "count": 8,
                },
            )
            rows = (j.get("QuotationCodeTable") or {}).get("Data") or []
            for row in rows:
                code = str(row.get("Code") or "").strip().upper()
                qid = str(row.get("QuoteID") or "").strip()
                if code == sym and qid.startswith(("105.", "106.", "107.")):
                    self._us_secid_cache[sym] = qid
                    return qid
        except Exception:
            pass

        # 2. Direct probe fallback across NASDAQ (105), NYSE (106), AMEX (107)
        for prefix in ("105", "106", "107"):
            cand = f"{prefix}.{sym}"
            try:
                j = self._get_json(
                    session,
                    _EASTMONEY_PUSH2_GET_URL,
                    params={"secid": cand, "fltt": 2, "fields": "f43,f57,f60"},
                )
                d = j.get("data")
                if d and (_to_float(d.get("f43")) or _to_float(d.get("f60"))):
                    self._us_secid_cache[sym] = cand
                    return cand
            except Exception:
                continue

        return f"105.{sym}"

    def fetch_quote(
        self,
        session: requests.Session,
        symbol: str,
        market: str,
    ) -> Tuple[Dict[str, Any], str]:
        """
        Fetch live quote (price, name, total_shares, market_cap, pe_ttm, pb, industry, trading_currency).
        Returns (quote_dict, secid).
        """
        mkt = market.upper()
        if mkt == "HK":
            code = normalize_hk_symbol(symbol)
            secid = f"116.{code}"
            default_ccy = "HKD"
        elif mkt == "US":
            code = normalize_us_symbol(symbol)
            secid = self.resolve_us_secid(session, code)
            default_ccy = "USD"
        else:
            raise ValueError(f"Unsupported market '{market}'. Expected 'HK' or 'US'.")

        today_str = shanghai_today_iso()
        try:
            j = self._get_json(
                session,
                _EASTMONEY_PUSH2_GET_URL,
                params={
                    "secid": secid,
                    "fltt": 2,
                    "fields": "f43,f57,f58,f60,f84,f85,f116,f117,f127,f162,f163,f164,f167,f172",
                },
            )
            d = j.get("data") or {}
            price = _to_float(d.get("f43"))
            if price is None or price <= 0:
                price = _to_float(d.get("f60"))
            if price is not None and price > 0:
                total_shares = _to_float(d.get("f84"))
                market_cap = _to_float(d.get("f116"))
                if (total_shares is None or total_shares <= 0) and market_cap and market_cap > 0:
                    total_shares = market_cap / price
                if (market_cap is None or market_cap <= 0) and total_shares and total_shares > 0:
                    market_cap = total_shares * price
                pe_ttm = _to_float(d.get("f164"))
                if pe_ttm is None or pe_ttm == 0:
                    pe_ttm = _to_float(d.get("f163"))
                pb = _to_float(d.get("f167"))
                trading_ccy = parse_currency_label(d.get("f172"), default=default_ccy)
                return {
                    "symbol": code,
                    "name": str(d.get("f58") or code).strip(),
                    "price": float(price),
                    "price_date": today_str,
                    "total_shares": total_shares,
                    "market_cap": market_cap,
                    "pe_ttm": pe_ttm if (pe_ttm is not None and pe_ttm != 0) else None,
                    "pb": pb if (pb is not None and pb > 0) else None,
                    "industry_name": str(d.get("f127") or "").strip(),
                    "trading_currency": trading_ccy,
                }, secid
        except Exception:
            pass

        # Fallback: Tencent qt.gtimg.cn (convert US underscore class tickers like BRK_B -> usBRK.B)
        if mkt == "HK":
            qt_candidates = [f"hk{code}"]
        elif "_" in code:
            qt_candidates = [f"us{code.replace('_', '.')}", f"us{code}"]
        else:
            qt_candidates = [f"us{code}"]

        parts: List[str] = []
        price = None
        for qt_sym in qt_candidates:
            for attempt in range(3):
                try:
                    r = session.get(f"https://qt.gtimg.cn/q={qt_sym}", timeout=self.timeout)
                    r.raise_for_status()
                    cand_parts = r.text.strip().split("~")
                    if len(cand_parts) >= 46:
                        cand_px = _to_float(cand_parts[3]) or _to_float(cand_parts[4])
                        if cand_px is not None and cand_px > 0:
                            parts = cand_parts
                            price = cand_px
                            break
                except Exception:
                    pass
                if attempt < 2:
                    time.sleep(0.35 * (attempt + 1))
            if parts and price is not None and price > 0:
                break

        if not parts or price is None or price <= 0:
            raise RuntimeError(f"Failed to fetch quote for {symbol} ({mkt}) from both EastMoney and Tencent.")
        name = parts[1].strip() or code
        mv_yi = _to_float(parts[45])
        market_cap = mv_yi * 1e8 if (mv_yi and mv_yi > 0) else None
        # Note: On Tencent qt.gtimg.cn, HK total_shares is parts[69] (parts[62] is a change/ratio field); US is parts[62].
        raw_sh_idx = 69 if mkt == "HK" else 62
        fallback_shares = _to_float(parts[raw_sh_idx]) if len(parts) > raw_sh_idx else None
        if fallback_shares is not None and fallback_shares <= 0:
            fallback_shares = None
        total_shares = (market_cap / price) if market_cap else fallback_shares
        pe_ttm = _to_float(parts[39])
        pb = _to_float(parts[58]) if mkt == "HK" and len(parts) > 58 else (_to_float(parts[51]) if len(parts) > 51 else None)
        return {
            "symbol": code,
            "name": name,
            "price": float(price),
            "price_date": today_str,
            "total_shares": total_shares,
            "market_cap": market_cap,
            "pe_ttm": pe_ttm if (pe_ttm is not None and pe_ttm != 0) else None,
            "pb": pb if (pb is not None and pb > 0) else None,
            "industry_name": "",
            "trading_currency": default_ccy,
        }, secid

    # ------------------------------------------------------------------
    # Financial Statement Fetchers (HK & US)
    # ------------------------------------------------------------------

    def _dc_query(
        self,
        session: requests.Session,
        report_name: str,
        flt: str,
        page_size: int = 300,
        sort_columns: str = "REPORT_DATE",
    ) -> List[Dict[str, Any]]:
        j = self._get_json(
            session,
            _EASTMONEY_DC_URL,
            params={
                "reportName": report_name,
                "columns": "ALL",
                "filter": flt,
                "pageNumber": 1,
                "pageSize": page_size,
                "sortTypes": -1,
                "sortColumns": sort_columns,
            },
        )
        return (j.get("result") or {}).get("data") or []

    @staticmethod
    def _pivot_eav_rows(
        rows: List[Dict[str, Any]],
        name_key: str,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """Pivot EastMoney EAV rows (REPORT_DATE + STD_ITEM_NAME/ITEM_NAME + AMOUNT) by date."""
        by_dt: Dict[str, Dict[str, Optional[float]]] = {}
        for r in rows:
            dt = str(r.get("REPORT_DATE") or "")[:10]
            nm = str(r.get(name_key) or "").strip()
            if not dt or len(dt) < 10 or not nm:
                continue
            val = _to_float(r.get("AMOUNT"))
            if val is not None:
                by_dt.setdefault(dt, {})[nm] = val
        return by_dt

    @staticmethod
    def _scale_row(row: Dict[str, Any], fx_mult: float) -> Dict[str, Any]:
        """Multiply all monetary fields in a canonical fs_row by fx_mult."""
        if abs(fx_mult - 1.0) < 1e-9:
            return row
        non_monetary = {"date", "report_date", "fiscal_year", "date_type_code"}
        out: Dict[str, Any] = {}
        for k, v in row.items():
            if k in non_monetary or v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
                out[k] = v
            else:
                out[k] = round(float(v) * fx_mult, 2)
        return out

    @staticmethod
    def _assign_annual_dates(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Assign unique YYYY-12-31 `date` keys to annual financial rows (while preserving
        actual `report_date`) so `data_builder.py` recognizes non-12-31 fiscal year ends
        (e.g., AAPL 09-26, MSFT 06-30, NVDA 01-26, BABA 03-31) as annual periods.
        """
        rows_sorted = sorted(rows, key=lambda r: str(r.get("report_date") or r.get("date") or ""))
        used_years: set = set()
        out: List[Dict[str, Any]] = []
        for r in rows_sorted:
            raw_dt = str(r.get("report_date") or r.get("date") or "")[:10]
            if len(raw_dt) < 10:
                continue
            yr = int(raw_dt[:4])
            # Companies with Jan/Feb/Mar fiscal year end (e.g. NVDA Jan 2026) correspond to prior calendar year
            # unless that year is already taken.
            mm = int(raw_dt[5:7])
            fy = yr - 1 if (mm <= 2 and (yr - 1) not in used_years) else yr
            if fy in used_years:
                fy = yr
            if fy in used_years:
                continue
            used_years.add(fy)
            rec = dict(r)
            rec["report_date"] = raw_dt
            rec["date"] = f"{fy}-12-31"
            out.append(rec)
        return out

    def _fetch_hk_statements(
        self,
        code: str,
        lookback_years: int,
        trading_currency: str,
        fx_rates: Dict[str, float],
    ) -> Tuple[List[Dict[str, Any]], str, str, float, str]:
        """
        Fetch HK annual financial statements from EastMoney F10 tables and convert to `trading_currency`.
        Note: EastMoney `RPT_HKF10_FN_*` tables normalize all HK issuers (including HKD/USD reporters
        like HSBC and HKEX) into CNY.
        Returns (fs_rows, report_currency, fetch_mode, fx_mult, org_industry).
        """
        secucode = f"{code}.HK"
        n_years = max(6, lookback_years + 2)
        cutoff_year = shanghai_today().year - n_years
        flt_ann = f'(SECUCODE="{secucode}")(DATE_TYPE_CODE="001")(REPORT_DATE>=\'{cutoff_year}-01-01\')'

        with ThreadPoolExecutor(max_workers=4) as ex:
            f_mi = ex.submit(self._dc_query, self._make_session(), "RPT_HKF10_FN_MAININDICATOR", flt_ann, n_years)
            f_inc = ex.submit(self._dc_query, self._make_session(), "RPT_HKF10_FN_INCOME_PC", flt_ann, 300)
            f_bs = ex.submit(self._dc_query, self._make_session(), "RPT_HKF10_FN_BALANCE_PC", flt_ann, 450)
            f_cf = ex.submit(self._dc_query, self._make_session(), "RPT_HKF10_FN_CASHFLOW_PC", flt_ann, 350)
            f_org = ex.submit(
                self._dc_query,
                self._make_session(),
                "RPT_HKF10_INFO_ORGPROFILE",
                f'(SECUCODE="{secucode}")',
                1,
                "SECUCODE",
            )
            mi_rows = f_mi.result()
            inc_rows = f_inc.result()
            bs_rows = f_bs.result()
            cf_rows = f_cf.result()
            try:
                org_rows = f_org.result()
            except Exception:
                org_rows = []

        org_industry = ""
        if org_rows:
            org_industry = str(
                org_rows[0].get("BELONG_INDUSTRY") or org_rows[0].get("INDUSTRY_TYPE") or ""
            ).strip()

        mi_by_dt = {str(r.get("REPORT_DATE") or "")[:10]: r for r in mi_rows if r.get("REPORT_DATE")}
        inc_by_dt = self._pivot_eav_rows(inc_rows, "STD_ITEM_NAME")
        bs_by_dt = self._pivot_eav_rows(bs_rows, "STD_ITEM_NAME")
        cf_by_dt = self._pivot_eav_rows(cf_rows, "STD_ITEM_NAME")

        all_dates = sorted(set(mi_by_dt) | set(inc_by_dt) | set(bs_by_dt))[-n_years:]

        # EastMoney HK F10 tables store amounts in CNY (even when CURRENCY column lists trading currency HKD)
        is_cny_trading = (trading_currency == "CNY") or any(
            str(r.get("IS_CNY_CODE")) == "1" for r in mi_rows[:1]
        )
        report_currency = "CNY"
        fx_mult = 1.0 if is_cny_trading else compute_fx_multiplier(report_currency, trading_currency, fx_rates)

        raw_rows: List[Dict[str, Any]] = []
        for dt in all_dates:
            mi = mi_by_dt.get(dt) or {}
            inc = inc_by_dt.get(dt) or {}
            bs = bs_by_dt.get(dt) or {}
            cf = cf_by_dt.get(dt) or {}

            revenue = (
                _to_float(mi.get("OPERATE_INCOME"))
                or _pick_first(inc, ("营运收入", "营业额", "经营收入总额", "营业总收入", "总营收"))
            )
            gross_profit = _to_float(mi.get("GROSS_PROFIT")) or _pick_first(inc, ("毛利",))
            cost_of_revenue = _pick_first(inc, ("营业成本", "销售成本", "营运支出"))
            if cost_of_revenue is None and revenue is not None and gross_profit is not None:
                cost_of_revenue = max(0.0, revenue - gross_profit)

            ebit = (
                _pick_first(inc, ("经营溢利", "营业利润", "经营利润", "除税前溢利"))
                or _to_float(mi.get("OPERATE_PROFIT"))
                or _to_float(mi.get("PRETAX_PROFIT"))
            )
            net_income = (
                _to_float(mi.get("HOLDER_PROFIT"))
                or _pick_first(inc, ("股东应占溢利", "归属于母公司股东净利润", "除税后溢利"))
            )
            income_tax = _pick_first(inc, ("税项", "所得税", "所得税费用"))

            cash = _sum_present(bs, ("现金及等价物", "短期存款")) or _to_float(mi.get("END_CASH"))
            st_debt = _sum_present(bs, ("短期贷款", "应付票据", "一年内到期的非流动负债"))
            lt_debt = _sum_present(bs, ("长期贷款", "应付票据(非流动)", "长期借款"))
            bonds = _pick_first(bs, ("应付债券", "债券"))
            leases = _sum_present(bs, ("融资租赁负债(流动)", "融资租赁负债(非流动)", "租赁负债(流动)", "租赁负债(非流动)", "租赁负债"))
            minority = _pick_first(bs, ("少数股东权益", "非控股股东权益", "非控制性权益"))
            book_value = (
                _to_float(mi.get("TOTAL_PARENT_EQUITY"))
                or _pick_first(bs, ("股东权益", "归属于母公司股东权益", "母公司拥有人应占权益", "总权益", "股东权益合计"))
            )
            receivables = _pick_first(bs, ("应收帐款", "应收账款", "应收贸易账款"))
            inventory = _pick_first(bs, ("存货",))
            payables = _pick_first(bs, ("应付帐款", "应付账款", "应付贸易账款"))
            goodwill = _pick_first(bs, ("商誉",))
            associates = _sum_present(bs, ("联营公司权益", "合营公司权益", "于联营公司之投资"))

            ocf = _to_float(mi.get("NETCASH_OPERATE")) or _pick_first(cf, ("经营业务现金净额", "经营活动产生的现金流量净额"))
            capex_raw = _sum_present(cf, ("购建固定资产", "购建无形资产及其他资产", "购买物业厂房及设备"))
            capex = abs(capex_raw) if capex_raw is not None else None
            da = _pick_first(cf, ("加:折旧及摊销", "折旧及摊销", "固定资产折旧"))

            row = {
                "report_date": dt,
                "date": dt,
                "revenue": revenue,
                "cost_of_revenue": cost_of_revenue,
                "ebit": ebit,
                "net_income": net_income,
                "income_tax": income_tax,
                "cash": cash,
                "short_term_debt": st_debt,
                "noncurrent_liab_1year": None,
                "long_term_debt": lt_debt,
                "bonds_payable": bonds,
                "lease_liabilities": leases,
                "minority_interest": minority,
                "book_value": book_value,
                "receivables": receivables,
                "inventory": inventory,
                "payables": payables,
                "goodwill": goodwill,
                "associate_investments": associates,
                "operating_cash_flow": ocf,
                "capex": capex,
                "da": da,
            }
            if any(row.get(k) is not None for k in ("revenue", "net_income", "book_value")):
                raw_rows.append(self._scale_row(row, fx_mult))

        fs_rows = self._assign_annual_dates(raw_rows)
        return fs_rows, report_currency, "eastmoney_hk_f10", fx_mult, org_industry

    def _fetch_us_statements(
        self,
        sym: str,
        lookback_years: int,
        trading_currency: str,
        fx_rates: Dict[str, float],
    ) -> Tuple[List[Dict[str, Any]], str, str, float, str, Optional[float]]:
        """
        Fetch US annual financial statements from EastMoney F10 tables and convert to `trading_currency` (USD).
        Supports general (`GMAININDICATOR`), bank (`BMAININDICATOR`), and insurer (`IMAININDICATOR`) issuers,
        and automatically handles foreign ADR reporting currencies (e.g. BABA CNY, NVO DKK).
        Returns (fs_rows, report_currency, fetch_mode, fx_mult, inferred_industry, latest_basic_eps).
        """
        n_years = max(6, lookback_years + 2)
        cutoff_year = shanghai_today().year - n_years
        flt_ann = f'(SECURITY_CODE="{sym}")(DATE_TYPE_CODE="001")(REPORT_DATE>=\'{cutoff_year}-01-01\')'

        with ThreadPoolExecutor(max_workers=4) as ex:
            f_mi = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_GMAININDICATOR", flt_ann, n_years)
            f_inc = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_INCOME", flt_ann, 300)
            f_bs = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_BALANCE", flt_ann, 400)
            f_cf = ex.submit(self._dc_query, self._make_session(), "RPT_USSK_FN_CASHFLOW", flt_ann, 300)
            mi_rows = f_mi.result()
            inc_rows = f_inc.result()
            bs_rows = f_bs.result()
            cf_rows = f_cf.result()

        fetch_mode = "eastmoney_us_f10"
        inferred_industry = ""
        if not mi_rows:
            # US banks use BMAININDICATOR; US insurers/financial conglomerates (e.g., BRK_B) use IMAININDICATOR
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_bmi = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_BMAININDICATOR", flt_ann, n_years)
                f_imi = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_IMAININDICATOR", flt_ann, n_years)
                try:
                    bmi_rows = f_bmi.result()
                except Exception:
                    bmi_rows = []
                try:
                    imi_rows = f_imi.result()
                except Exception:
                    imi_rows = []
            if bmi_rows:
                mi_rows = bmi_rows
                fetch_mode = "eastmoney_us_f10_bank"
                inferred_industry = "银行"
            elif imi_rows:
                mi_rows = imi_rows
                fetch_mode = "eastmoney_us_f10_ins"
                inferred_industry = "保险"

        if not bs_rows and inferred_industry:
            alt_bs_tbl = "RPT_USF10_FN_BBALANCE" if inferred_industry == "银行" else "RPT_USF10_FN_IBALANCE"
            try:
                bs_rows = self._dc_query(self._make_session(), alt_bs_tbl, flt_ann, 400)
            except Exception:
                pass

        # Detect reporting currency from EastMoney CURRENCY / CURRENCY_ABBR column
        raw_ccy = None
        for src in (mi_rows, inc_rows, bs_rows):
            if src:
                raw_ccy = src[0].get("CURRENCY") or src[0].get("CURRENCY_ABBR")
                if raw_ccy:
                    break
        report_currency = parse_currency_label(raw_ccy, default="USD")
        fx_mult = compute_fx_multiplier(report_currency, trading_currency, fx_rates)

        mi_by_dt = {str(r.get("REPORT_DATE") or "")[:10]: r for r in mi_rows if r.get("REPORT_DATE")}
        inc_by_dt = self._pivot_eav_rows(inc_rows, "ITEM_NAME")
        bs_by_dt = self._pivot_eav_rows(bs_rows, "ITEM_NAME")
        cf_by_dt = self._pivot_eav_rows(cf_rows, "ITEM_NAME")

        all_dates = sorted(set(mi_by_dt) | set(inc_by_dt) | set(bs_by_dt))[-n_years:]

        raw_rows: List[Dict[str, Any]] = []
        latest_basic_eps: Optional[float] = None
        for dt in all_dates:
            mi = mi_by_dt.get(dt) or {}
            inc = inc_by_dt.get(dt) or {}
            bs = bs_by_dt.get(dt) or {}
            cf = cf_by_dt.get(dt) or {}

            revenue = (
                _to_float(mi.get("OPERATE_INCOME"))
                or _to_float(mi.get("TOTAL_INCOME"))
                or _to_float(mi.get("NET_INTEREST_INCOME"))
                or _pick_first(inc, ("营业收入", "主营收入", "总收入", "营收", "净利息收入"))
            )
            gross_profit = _to_float(mi.get("GROSS_PROFIT")) or _pick_first(inc, ("毛利",))
            cost_of_revenue = _pick_first(inc, ("营业成本", "主营成本", "销售成本"))
            if cost_of_revenue is None and revenue is not None and gross_profit is not None:
                cost_of_revenue = max(0.0, revenue - gross_profit)

            ebit = _pick_first(inc, ("营业利润", "经营利润", "持续经营税前利润", "税前利润"))
            net_income = (
                _to_float(mi.get("PARENT_HOLDER_NETPROFIT"))
                or _pick_first(inc, ("归属于母公司股东净利润", "归属于普通股股东净利润", "净利润", "持续经营净利润"))
            )
            income_tax = _pick_first(inc, ("所得税", "所得税费用"))

            cash = _sum_present(bs, ("现金及现金等价物", "有价证券投资(流动)", "短期投资"))
            st_debt = _sum_present(bs, ("短期债务", "短期借款", "应付票据(流动)", "一年内到期的长期负债"))
            lt_debt = _sum_present(bs, ("长期负债", "长期债务", "长期借款"))
            bonds = _pick_first(bs, ("应付债券",))
            leases = _sum_present(bs, ("租赁负债(流动)", "租赁负债(非流动)", "经营租赁负债(流动)", "经营租赁负债(非流动)", "融资租赁负债"))
            minority = _pick_first(bs, ("少数股东权益", "非控制性权益"))
            book_value = _pick_first(bs, ("归属于母公司股东权益", "普通股股东权益", "股东权益合计", "总股东权益"))
            if book_value is None:
                roe_pct = _to_float(mi.get("ROE")) or _to_float(mi.get("ROE_AVG"))
                if net_income is not None and net_income > 0 and roe_pct is not None and roe_pct > 0.5:
                    book_value = net_income / (roe_pct / 100.0)
            receivables = _pick_first(bs, ("应收账款", "应收账款净额"))
            inventory = _pick_first(bs, ("存货",))
            payables = _pick_first(bs, ("应付账款",))
            goodwill = _pick_first(bs, ("商誉",))
            associates = _pick_first(bs, ("长期股权投资", "权益法投资"))

            ocf = _pick_first(cf, ("经营活动产生的现金流量净额",))
            capex_raw = _pick_first(cf, ("购买固定资产", "资本性支出", "购建固定资产、无形资产和其他长期资产支付的现金"))
            capex = abs(capex_raw) if capex_raw is not None else None
            da = _pick_first(cf, ("折旧及摊销", "折旧和摊销"))

            eps_val = (
                _to_float(mi.get("BASIC_EPS"))
                or _to_float(mi.get("BASIC_EPS_CS"))
                or _to_float(mi.get("DILUTED_EPS"))
                or _to_float(mi.get("DILUTED_EPS_CS"))
            )
            if eps_val is not None and abs(eps_val) > 1e-6:
                latest_basic_eps = eps_val * fx_mult

            row = {
                "report_date": dt,
                "date": dt,
                "revenue": revenue,
                "cost_of_revenue": cost_of_revenue,
                "ebit": ebit,
                "net_income": net_income,
                "income_tax": income_tax,
                "cash": cash,
                "short_term_debt": st_debt,
                "noncurrent_liab_1year": None,
                "long_term_debt": lt_debt,
                "bonds_payable": bonds,
                "lease_liabilities": leases,
                "minority_interest": minority,
                "book_value": book_value,
                "receivables": receivables,
                "inventory": inventory,
                "payables": payables,
                "goodwill": goodwill,
                "associate_investments": associates,
                "operating_cash_flow": ocf,
                "capex": capex,
                "da": da,
            }
            if any(row.get(k) is not None for k in ("revenue", "net_income", "book_value")):
                raw_rows.append(self._scale_row(row, fx_mult))

        fs_rows = self._assign_annual_dates(raw_rows)
        return fs_rows, report_currency, fetch_mode, fx_mult, inferred_industry, latest_basic_eps

    # ------------------------------------------------------------------
    # Historical Monthly Prices & Fundamental History
    # ------------------------------------------------------------------

    def _fetch_tencent_monthly_prices(
        self,
        session: requests.Session,
        secid: str,
        months: int = 65,
    ) -> List[Tuple[str, float]]:
        """Fallback: fetch ~5Y monthly forward-adjusted closes from Tencent fqkline API."""
        if "." not in secid:
            return []
        mkt_id, code = secid.split(".", 1)
        code = code.strip().upper()
        if not code:
            return []
        if mkt_id == "116":
            candidates = [f"hk{code.zfill(5)}"]
        elif mkt_id == "105":
            candidates = [f"us{code}.OQ", f"us{code}.N", f"us{code}.A", f"us{code}"]
        elif mkt_id == "106":
            candidates = [f"us{code}.N", f"us{code}.OQ", f"us{code}.A", f"us{code}"]
        elif mkt_id == "107":
            candidates = [f"us{code}.A", f"us{code}.N", f"us{code}.OQ", f"us{code}"]
        else:
            candidates = [f"us{code}.N", f"us{code}.OQ", f"us{code}.A", f"us{code}"]

        best: List[Tuple[str, float]] = []
        for qt_sym in candidates:
            try:
                r = session.get(
                    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                    params={"param": f"{qt_sym},month,,,{months},qfq"},
                    timeout=self.timeout,
                )
                r.raise_for_status()
                j = r.json()
                data_obj = (j.get("data") or {}).get(qt_sym) or {}
                klines = data_obj.get("qfqmonth") or data_obj.get("month") or []
                parsed: List[Tuple[str, float]] = []
                for row in klines:
                    if isinstance(row, list) and len(row) >= 3:
                        dt = str(row[0])[:10]
                        px = _to_float(row[2])
                        if dt and px is not None and px > 0:
                            parsed.append((dt, float(px)))
                if len(parsed) > len(best):
                    best = parsed
                if len(best) >= 12:
                    break
            except Exception:
                continue
        return best

    def fetch_historical_monthly_prices(
        self,
        session: requests.Session,
        secid: str,
        months: int = 65,
    ) -> List[Tuple[str, float]]:
        """Fetch ~5Y monthly forward-adjusted closes from EastMoney push2his kline API with Tencent fallback."""
        out: List[Tuple[str, float]] = []
        try:
            j = self._get_json(
                session,
                _EASTMONEY_KLINE_URL,
                params={
                    "secid": secid,
                    "fields1": "f1,f2,f3",
                    "fields2": "f51,f53",
                    "klt": 103,
                    "fqt": 1,
                    "lmt": months,
                    "end": "20500101",
                },
            )
            klines = (j.get("data") or {}).get("klines") or []
            for item in klines:
                parts = str(item).split(",")
                if len(parts) >= 2:
                    dt = parts[0][:10]
                    px = _to_float(parts[1])
                    if dt and px is not None and px > 0:
                        out.append((dt, float(px)))
        except Exception:
            out = []
        if len(out) >= 12:
            return out
        fallback = self._fetch_tencent_monthly_prices(session, secid, months=months)
        return fallback if len(fallback) > len(out) else out

    @staticmethod
    def build_fundamental_history(
        fs_rows: List[Dict[str, Any]],
        monthly_prices: List[Tuple[str, float]],
        total_shares: Optional[float],
        quote_pe_ttm: Optional[float] = None,
        quote_pb: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Synthesize 5Y monthly valuation multiples (pe_ttm, pb, ps_ttm) aligned to actual report dates."""
        if not fs_rows or not monthly_prices or not total_shares or total_shares <= 0:
            return []

        sorted_fs = sorted(fs_rows, key=lambda r: str(r.get("report_date") or r.get("date") or ""))
        hist: List[Dict[str, Any]] = []

        for dt, px in monthly_prices:
            avail = [r for r in sorted_fs if str(r.get("report_date") or r.get("date") or "")[:10] <= dt]
            if not avail:
                continue
            latest = avail[-1]
            mc = px * float(total_shares)
            ni = _to_float(latest.get("net_income"))
            rev = _to_float(latest.get("revenue"))
            bv = _to_float(latest.get("book_value"))

            rec: Dict[str, Any] = {"date": dt, "sp": round(px, 3), "mc": round(mc, 2)}
            if ni and ni > 0:
                pe = mc / ni
                if 1.0 <= pe <= 250.0:
                    rec["pe_ttm"] = round(pe, 2)
            if bv and bv > 0:
                pb = mc / bv
                if 0.1 <= pb <= 80.0:
                    rec["pb"] = round(pb, 2)
            if rev and rev > 0:
                ps = mc / rev
                if 0.05 <= ps <= 80.0:
                    rec["ps_ttm"] = round(ps, 2)
            if any(k in rec for k in ("pe_ttm", "pb", "ps_ttm")):
                hist.append(rec)

        if hist:
            last = hist[-1]
            if quote_pe_ttm is not None and 1.0 <= float(quote_pe_ttm) <= 250.0:
                last["pe_ttm"] = round(float(quote_pe_ttm), 2)
            if quote_pb is not None and 0.1 <= float(quote_pb) <= 80.0:
                last["pb"] = round(float(quote_pb), 2)
        return hist

    # ------------------------------------------------------------------
    # Universe Fetcher (HK & US)
    # ------------------------------------------------------------------

    def fetch_universe(self, market: str = "HK", limit: int = 50) -> List[Dict[str, Any]]:
        """
        Fetch top HK or US equities by market cap / scale for batch scanning.
        Tries EastMoney clist API first, falling back cleanly to EastMoney datacenter F10 tables.
        """
        mkt = market.upper()
        if mkt not in ("HK", "US"):
            raise ValueError(f"Unsupported market '{market}'. Expected 'HK' or 'US'.")

        session = self._make_session()
        limit = max(1, min(500, int(limit)))

        # 1. Try EastMoney push2 clist API
        fs_filter = (
            "m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2"
            if mkt == "HK"
            else "m:105,m:106,m:107"
        )
        try:
            with _PUSH2_SEMAPHORE:
                resp = session.get(
                    _EASTMONEY_PUSH2_CLIST_URL,
                    params={
                        "pn": "1",
                        "pz": str(limit),
                        "po": "1",
                        "np": "1",
                        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                        "fltt": "2",
                        "invt": "2",
                        "fid": "f20",
                        "fs": fs_filter,
                        "fields": "f12,f13,f14,f2,f20,f9,f23,f100",
                    },
                    timeout=8,
                )
            if resp.status_code == 200 and resp.text.strip().startswith("{"):
                diff = (resp.json().get("data") or {}).get("diff") or []
                out: List[Dict[str, Any]] = []
                for x in diff:
                    sym = normalize_hk_symbol(x.get("f12", "")) if mkt == "HK" else normalize_us_symbol(x.get("f12", ""))
                    if not sym or (mkt == "HK" and sym.startswith("8")):
                        continue
                    out.append({
                        "symbol": sym,
                        "name": str(x.get("f14") or sym).strip(),
                        "market": mkt,
                        "secid": f"{x.get('f13', 116 if mkt == 'HK' else 105)}.{sym}",
                        "price": _to_float(x.get("f2")),
                        "market_cap": _to_float(x.get("f20")),
                        "pe_ttm": _to_float(x.get("f9")),
                        "pb": _to_float(x.get("f23")),
                        "industry": str(x.get("f100") or "").strip(),
                    })
                if out:
                    return out[:limit]
        except Exception:
            pass

        # 2. Reliable fallback: EastMoney datacenter F10 universe query
        seen: set = set()
        results: List[Dict[str, Any]] = []
        if mkt == "HK":
            rows = self._dc_query(
                session,
                "RPT_HKF10_FN_MAININDICATOR",
                '(DATE_TYPE_CODE="001")(REPORT_DATE>=\'2025-01-01\')',
                page_size=min(500, limit * 3),
                sort_columns="TOTAL_MARKET_CAP",
            )
            for r in rows:
                sc = normalize_hk_symbol(str(r.get("SECURITY_CODE") or ""))
                # Exclude RMB dual-counter shares (8xxxx)
                if not sc or sc.startswith("8") or sc in seen:
                    continue
                seen.add(sc)
                results.append({
                    "symbol": sc,
                    "name": str(r.get("SECURITY_NAME_ABBR") or sc).strip(),
                    "market": "HK",
                    "secid": f"116.{sc}",
                    "market_cap": _to_float(r.get("TOTAL_MARKET_CAP")),
                    "pe_ttm": _to_float(r.get("PE_TTM")),
                    "pb": _to_float(r.get("PB_TTM")),
                })
                if len(results) >= limit:
                    break
        else:
            rows = self._dc_query(
                session,
                "RPT_USF10_FN_GMAININDICATOR",
                '(DATE_TYPE_CODE="001")(CURRENCY="美元")(REPORT_DATE>=\'2025-01-01\')',
                page_size=min(500, limit * 3),
                sort_columns="PARENT_HOLDER_NETPROFIT",
            )
            for r in rows:
                sc = normalize_us_symbol(str(r.get("SECURITY_CODE") or ""))
                if not sc or sc in seen:
                    continue
                seen.add(sc)
                secucode = str(r.get("SECUCODE") or "")
                prefix = "106" if secucode.endswith(".N") else ("107" if secucode.endswith(".A") else "105")
                results.append({
                    "symbol": sc,
                    "name": str(r.get("SECURITY_NAME_ABBR") or sc).strip(),
                    "market": "US",
                    "secid": f"{prefix}.{sc}",
                    "revenue": _to_float(r.get("OPERATE_INCOME")),
                    "net_income": _to_float(r.get("PARENT_HOLDER_NETPROFIT")),
                })
                if len(results) >= limit:
                    break

        return results[:limit]

    # ------------------------------------------------------------------
    # Share-Count Sanity Guard & Cached Peer Multiples Pool
    # ------------------------------------------------------------------

    @staticmethod
    def _reconcile_shares_and_market_cap(
        price: Optional[float],
        total_shares: Optional[float],
        market_cap: Optional[float],
        latest_fs: Optional[Dict[str, Any]] = None,
        latest_basic_eps: Optional[float] = None,
    ) -> Tuple[Optional[float], Optional[float]]:
        """
        Verify and reconcile share count & market cap against price and EPS:
        1. Guard against severely unit-corrupted quote market_cap (e.g. AL returning $13K vs $3B revenue).
        2. Whenever price > 0 and market_cap > 0, if shares is missing/<=0 or
           abs(shares * price / market_cap - 1.0) > 0.5, override shares = market_cap / price.
        3. If shares/market_cap is missing (or invalidated), derive shares = abs(net_income / basic_eps).
        """
        px = _to_float(price)
        sh = _to_float(total_shares)
        mc = _to_float(market_cap)
        fs = latest_fs or {}
        rev = _to_float(fs.get("revenue"))
        ni = _to_float(fs.get("net_income"))
        bv = _to_float(fs.get("book_value"))

        # Guard 1: Detect corrupted tiny market_cap (off by >200x vs reported financials)
        ref_scale = max(abs(rev or 0.0), abs(ni or 0.0), abs(bv or 0.0))
        if mc is not None and mc > 0 and ref_scale > 1e7 and mc < 0.005 * ref_scale:
            mc = None
            sh = None

        # Guard 2: Reconcile shares against market_cap / price (catches ADR ratio / unit mismatches)
        if px is not None and px > 0 and mc is not None and mc > 0:
            if sh is None or sh <= 0 or abs((sh * px / mc) - 1.0) > 0.5:
                sh = mc / px

        # Guard 3: Derive shares from abs(net_income / basic_eps) when market_cap/shares unavailable
        if (sh is None or sh <= 0) and ni is not None and ni != 0 and latest_basic_eps is not None and abs(latest_basic_eps) > 1e-6:
            sh = abs(ni / latest_basic_eps)
            if px is not None and px > 0:
                mc = sh * px

        return sh, mc

    def _fetch_tencent_batch_multiples(
        self,
        session: requests.Session,
        symbols: List[str],
        market: str,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """Batch-fetch PE_TTM and PB from Tencent qt.gtimg.cn (no push2 calls)."""
        out: Dict[str, Dict[str, Optional[float]]] = {}
        mkt = market.upper()
        for i in range(0, len(symbols), 40):
            chunk = symbols[i : i + 40]
            qt_map: Dict[str, str] = {}
            qt_list: List[str] = []
            for sym in chunk:
                qt = f"hk{sym}" if mkt == "HK" else f"us{sym.replace('_', '.')}"
                qt_map[qt] = sym
                qt_list.append(qt)
            try:
                r = session.get(f"https://qt.gtimg.cn/q={','.join(qt_list)}", timeout=self.timeout)
                if r.status_code != 200:
                    continue
                for line in r.text.strip().splitlines():
                    if "=" not in line:
                        continue
                    lhs, rhs = line.split("=", 1)
                    qt_key = lhs.replace("v_", "").strip()
                    matched_sym = qt_map.get(qt_key)
                    if not matched_sym:
                        continue
                    sym = matched_sym
                    parts = rhs.strip().strip('";').split("~")
                    if len(parts) < 52:
                        continue
                    pe = _to_float(parts[39])
                    pb = _to_float(parts[58]) if (mkt == "HK" and len(parts) > 58) else _to_float(parts[51])
                    out[sym] = {
                        "pe_ttm": pe if (pe is not None and 1.0 <= pe <= 120.0) else None,
                        "pb": pb if (pb is not None and 0.1 <= pb <= 50.0) else None,
                    }
            except Exception:
                continue
        return out

    def get_peer_pool(self, market: str = "HK") -> List[Dict[str, Any]]:
        """
        Build and cache (in-memory per day) a resilient peer multiples pool from EastMoney datacenter
        (+ batch Tencent quotes for US), completely avoiding per-stock push2 rate-limiting.
        """
        mkt = market.upper()
        today_iso = shanghai_today_iso()
        cache_key = (mkt, today_iso)
        with _PEER_POOL_LOCK:
            if cache_key in self._peer_pool_cache:
                return list(self._peer_pool_cache[cache_key])

        session = self._make_session()
        pool: List[Dict[str, Any]] = []
        seen: set = set()

        if mkt == "HK":
            fin_kw = (
                "银行", "保险", "证券", "金融", "金租", "租赁", "信托", "汇丰", "友邦",
                "港交所", "中银", "平安", "太保", "人寿", "国寿", "财险", "恒生", "东亚",
                "渣打", "银河", "中信建投", "中金", "广发", "招商", "光大",
            )
            try:
                rows = self._dc_query(
                    session,
                    "RPT_HKF10_FN_MAININDICATOR",
                    '(DATE_TYPE_CODE="001")(REPORT_DATE>=\'2025-01-01\')',
                    page_size=120,
                    sort_columns="TOTAL_MARKET_CAP",
                )
            except Exception:
                rows = []
            for r in rows:
                sc = normalize_hk_symbol(str(r.get("SECURITY_CODE") or ""))
                if not sc or sc.startswith("8") or sc in seen:
                    continue
                pe = _to_float(r.get("PE_TTM"))
                pb = _to_float(r.get("PB_TTM"))
                pe_ok = round(pe, 2) if (pe is not None and 1.0 <= pe <= 120.0) else None
                pb_ok = round(pb, 2) if (pb is not None and 0.1 <= pb <= 50.0) else None
                if pe_ok is None and pb_ok is None:
                    continue
                seen.add(sc)
                nm = str(r.get("SECURITY_NAME_ABBR") or sc).strip()
                sector = "financial" if any(k in nm for k in fin_kw) else "general"
                entry: Dict[str, Any] = {"stockCode": sc, "name": nm, "sector": sector}
                if pe_ok is not None:
                    entry["pe_ttm"] = pe_ok
                if pb_ok is not None:
                    entry["pb"] = pb_ok
                pool.append(entry)
        else:
            # US: fetch general + bank + insurer leaders from EastMoney datacenter in parallel
            flt_us = '(DATE_TYPE_CODE="001")(CURRENCY="美元")(REPORT_DATE>=\'2025-01-01\')'
            flt_fin = '(DATE_TYPE_CODE="001")(REPORT_DATE>=\'2025-01-01\')'
            with ThreadPoolExecutor(max_workers=3) as ex:
                f_g = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_GMAININDICATOR", flt_us, 40, "PARENT_HOLDER_NETPROFIT")
                f_b = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_BMAININDICATOR", flt_fin, 20, "PARENT_HOLDER_NETPROFIT")
                f_i = ex.submit(self._dc_query, self._make_session(), "RPT_USF10_FN_IMAININDICATOR", flt_fin, 15, "PARENT_HOLDER_NETPROFIT")
                try:
                    g_rows = f_g.result()
                except Exception:
                    g_rows = []
                try:
                    b_rows = f_b.result()
                except Exception:
                    b_rows = []
                try:
                    i_rows = f_i.result()
                except Exception:
                    i_rows = []

            raw_entries: List[Dict[str, str]] = []
            for rows_src, sec_tag in ((b_rows, "bank"), (i_rows, "insurance"), (g_rows, "general")):
                for r in rows_src:
                    sc = normalize_us_symbol(str(r.get("SECURITY_CODE") or ""))
                    if not sc or sc in seen:
                        continue
                    seen.add(sc)
                    raw_entries.append({
                        "stockCode": sc,
                        "name": str(r.get("SECURITY_NAME_ABBR") or sc).strip(),
                        "sector": sec_tag,
                    })

            mults = self._fetch_tencent_batch_multiples(session, [x["stockCode"] for x in raw_entries], "US")
            for item in raw_entries:
                m = mults.get(item["stockCode"]) or {}
                raw_pe = m.get("pe_ttm")
                raw_pb = m.get("pb")
                pe_ok = round(float(raw_pe), 2) if raw_pe is not None else None
                pb_ok = round(float(raw_pb), 2) if raw_pb is not None else None
                if pe_ok is None and pb_ok is None:
                    continue
                _u_sec, _ = lookup_us_industry(item["stockCode"])
                entry = {"stockCode": item["stockCode"], "name": item["name"], "sector": item["sector"], "gics_sector": _u_sec}
                if pe_ok is not None:
                    entry["pe_ttm"] = pe_ok
                if pb_ok is not None:
                    entry["pb"] = pb_ok
                pool.append(entry)

        with _PEER_POOL_LOCK:
            if pool:
                self._peer_pool_cache[cache_key] = list(pool)
        return pool

    # ------------------------------------------------------------------
    # Main Entry Point: fetch_company_bundle
    # ------------------------------------------------------------------

    def fetch_latest_interim(
        self,
        symbol: str,
        market: str = "HK",
        latest_annual_date: str = "",
        fx_mult: float = 1.0,
    ) -> Optional[Dict[str, Any]]:
        """Fetch the latest interim/quarterly summary row newer than latest_annual_date (HK/US)."""
        mkt = market.upper()
        cutoff = latest_annual_date[:10] if latest_annual_date else f"{shanghai_today().year - 1}-12-31"
        try:
            sess = self._make_session()
            if mkt == "HK":
                code = str(symbol).upper().replace(".HK", "").zfill(5)
                flt = f'(SECUCODE="{code}.HK")(REPORT_DATE>\'{cutoff}\')'
                rows = self._dc_query(sess, "RPT_HKF10_FN_MAININDICATOR", flt, 6)
                if not rows:
                    return None
                rows.sort(key=lambda r: str(r.get("REPORT_DATE") or ""), reverse=True)
                top = rows[0]
                rdate = str(top.get("REPORT_DATE") or "")[:10]
                if not rdate or rdate <= cutoff:
                    return None
                return self._scale_row(
                    {
                        "report_date": rdate,
                        "date_type_code": str(top.get("DATE_TYPE_CODE") or ""),
                        "revenue": _to_float(top.get("OPERATE_INCOME")),
                        "net_income": _to_float(top.get("HOLDER_PROFIT")),
                        "operating_cash_flow": _to_float(top.get("NETCASH_OPERATE")),
                        "book_value": _to_float(top.get("TOTAL_PARENT_EQUITY")),
                        "cash": _to_float(top.get("END_CASH")),
                    },
                    fx_mult,
                )
            else:
                sym = str(symbol).upper().split(".")[0]
                for tbl in ("RPT_USF10_FN_GMAININDICATOR", "RPT_USF10_FN_BMAININDICATOR", "RPT_USF10_FN_IMAININDICATOR"):
                    flt = f'(SECURITY_CODE="{sym}")(REPORT_DATE>\'{cutoff}\')'
                    rows = self._dc_query(sess, tbl, flt, 8)
                    if rows:
                        rows.sort(key=lambda r: str(r.get("REPORT_DATE") or ""), reverse=True)
                        # Prefer cumulative YTD interim (002/004/001) over standalone quarter if same date
                        best = rows[0]
                        top_dt = str(best.get("REPORT_DATE") or "")[:10]
                        for cand in rows:
                            if str(cand.get("REPORT_DATE") or "")[:10] == top_dt and str(cand.get("DATE_TYPE_CODE") or "") in ("001", "004", "002"):
                                best = cand
                                break
                        if not top_dt or top_dt <= cutoff:
                            return None
                        return self._scale_row(
                            {
                                "report_date": top_dt,
                                "date_type_code": str(best.get("DATE_TYPE_CODE") or ""),
                                "revenue": _to_float(best.get("OPERATE_INCOME") if best.get("OPERATE_INCOME") is not None else best.get("TOTAL_OPERATE_INCOME")),
                                "net_income": _to_float(best.get("PARENT_HOLDER_NETPROFIT") if best.get("PARENT_HOLDER_NETPROFIT") is not None else best.get("NET_PROFIT")),
                                "operating_cash_flow": _to_float(best.get("NETCASH_OPERATE")),
                                "book_value": _to_float(best.get("TOTAL_PARENT_EQUITY") if best.get("TOTAL_PARENT_EQUITY") is not None else best.get("HOLDER_EQUITY")),
                                "cash": _to_float(best.get("END_CASH") if best.get("END_CASH") is not None else best.get("CASH_EQUIVALENT")),
                            },
                            fx_mult,
                        )
        except Exception:
            return None
        return None

    def fetch_company_bundle(
        self,
        symbol: str,
        market: str = "HK",
        lookback_years: int = 5,
        preloaded_quote: Optional[Dict[str, Any]] = None,
        peers_raw: Optional[List[Dict[str, Any]]] = None,
        auto_peers: bool = False,
        include_history: bool = True,
    ) -> Dict[str, Any]:
        """
        Fetch complete HK or US equity valuation bundle compatible with `data_builder.build_valuation_input()`.
        """
        mkt = market.upper()
        if mkt not in ("HK", "US"):
            raise ValueError(f"EastMoneyGlobalAdapter supports market='HK' or 'US', got '{market}'.")

        norm_sym = normalize_hk_symbol(symbol) if mkt == "HK" else normalize_us_symbol(symbol)
        fetch_warnings: List[str] = []

        # Step 1: Fetch quote, FX rates, and 10Y US Treasury yield concurrently
        def _task_quote() -> Tuple[Dict[str, Any], str]:
            if preloaded_quote is not None:
                sec = f"116.{norm_sym}" if mkt == "HK" else self.resolve_us_secid(self._make_session(), norm_sym)
                return dict(preloaded_quote), sec
            return self.fetch_quote(self._make_session(), norm_sym, mkt)

        with ThreadPoolExecutor(max_workers=3) as ex:
            f_q = ex.submit(_task_quote)
            f_fx = ex.submit(self.fetch_fx_rates)
            f_rf = ex.submit(self.fetch_risk_free_rate, mkt)

            q: Dict[str, Any] = {}
            secid = f"116.{norm_sym}" if mkt == "HK" else f"105.{norm_sym}"
            try:
                q, secid = f_q.result()
            except Exception as exc:
                fetch_warnings.append(f"Quote fetch failed: {exc}")

            try:
                fx_rates = f_fx.result()
            except Exception:
                fx_rates = dict(_DEFAULT_FX_RATES)

            try:
                rf_rate = f_rf.result()
            except Exception:
                rf_rate = 0.042

        trading_currency = parse_currency_label(
            q.get("trading_currency"),
            default="HKD" if mkt == "HK" else "USD",
        )

        # Step 2: Fetch financial statements + 5Y monthly prices concurrently
        def _task_fs():
            if mkt == "HK":
                rows, rpt_ccy, mode, fx_m, org_ind = self._fetch_hk_statements(
                    norm_sym, lookback_years, trading_currency, fx_rates
                )
                return rows, rpt_ccy, mode, fx_m, org_ind, None
            return self._fetch_us_statements(norm_sym, lookback_years, trading_currency, fx_rates)

        def _task_kline():
            if not include_history:
                return []
            return self.fetch_historical_monthly_prices(
                self._make_session(),
                secid,
                months=max(65, lookback_years * 12 + 5),
            )

        fs_rows: List[Dict[str, Any]] = []
        report_currency = "CNY" if mkt == "HK" else "USD"
        fetch_mode = f"eastmoney_{mkt.lower()}_f10"
        fx_mult = 1.0
        org_industry = ""
        latest_basic_eps: Optional[float] = None
        monthly_prices: List[Tuple[str, float]] = []

        with ThreadPoolExecutor(max_workers=2) as ex:
            f_fs = ex.submit(_task_fs)
            f_kl = ex.submit(_task_kline)

            try:
                fs_rows, report_currency, fetch_mode, fx_mult, org_industry, latest_basic_eps = f_fs.result()
            except Exception as exc:
                fetch_warnings.append(f"Financial statements fetch failed: {exc}")

            try:
                monthly_prices = f_kl.result()
            except Exception as exc:
                fetch_warnings.append(f"Monthly kline fetch failed: {exc}")

        if include_history and not monthly_prices:
            time.sleep(0.3)
            monthly_prices = self.fetch_historical_monthly_prices(
                self._make_session(),
                secid,
                months=max(65, lookback_years * 12 + 5),
            )

        name = q.get("name") or norm_sym
        raw_ind = str(q.get("industry_name") or "").strip()
        us_gics_sector, us_gics_ind = lookup_us_industry(norm_sym) if mkt == "US" else ("", "")
        us_static_label = f"{us_gics_sector} - {us_gics_ind}".strip(" -") if (us_gics_sector or us_gics_ind) else ""
        is_us_reit_or_re = bool(
            mkt == "US"
            and any(k in us_static_label.lower() for k in ("real estate investment trust", "reit", "real estate"))
        )
        # Guard: US REITs / Real Estate must override EastMoney's BMAININDICATOR/IMAININDICATOR bank/insurer mislabeling
        if is_us_reit_or_re:
            industry_name = us_static_label
        elif (
            mkt == "US"
            and org_industry in ("银行", "保险", "金融")
            and not any(k in raw_ind.lower() for k in ("银行", "保险", "证券", "金融", "bank", "insurance", "financial"))
        ):
            industry_name = org_industry
        else:
            industry_name = raw_ind or us_static_label or org_industry or ""

        latest_fs = fs_rows[-1] if fs_rows else {}
        total_shares, reconciled_mc = self._reconcile_shares_and_market_cap(
            price=q.get("price"),
            total_shares=q.get("total_shares"),
            market_cap=q.get("market_cap"),
            latest_fs=latest_fs,
            latest_basic_eps=latest_basic_eps,
        )
        if reconciled_mc is not None:
            q["market_cap"] = reconciled_mc

        # Fallback: derive book_value from market_cap / pb on latest row if balance sheet equity is missing
        if fs_rows and fs_rows[-1].get("book_value") is None:
            q_pb = _to_float(q.get("pb"))
            if reconciled_mc and reconciled_mc > 0 and q_pb and q_pb > 0:
                fs_rows[-1]["book_value"] = round(reconciled_mc / q_pb, 2)

        latest_candle: Dict[str, Any] = {}
        _q_px = _to_float(q.get("price"))
        if _q_px is not None and _q_px > 0:
            latest_candle = {"date": q.get("price_date") or shanghai_today_iso(), "close": _q_px}
        else:
            fetch_warnings.append("Missing latest price from quote endpoint.")

        if not latest_candle and not fs_rows:
            raise RuntimeError(
                f"EastMoneyGlobalAdapter failed to fetch both price and statements for {norm_sym} ({mkt}): "
                f"{'; '.join(fetch_warnings)}"
            )

        fund_hist: List[Dict[str, Any]] = []
        if include_history and fs_rows and total_shares and monthly_prices:
            fund_hist = self.build_fundamental_history(
                fs_rows=fs_rows,
                monthly_prices=monthly_prices,
                total_shares=total_shares,
                quote_pe_ttm=q.get("pe_ttm"),
                quote_pb=q.get("pb"),
            )

        resolved_peers = list(peers_raw) if peers_raw else []
        if auto_peers and not resolved_peers:
            try:
                pool = self.get_peer_pool(market=mkt)
                ind_low = industry_name.lower()
                is_reit_or_re = any(k in ind_low for k in ("real estate investment trust", "reit", "real estate", "不动产信托"))
                is_fin_target = (not is_reit_or_re) and any(
                    k in ind_low
                    for k in ("银行", "保险", "证券", "券商", "金融", "租赁", "信托", "bank", "insurance", "broker", "financial", "finance")
                )
                is_bank_target = any(k in ind_low for k in ("银行", "bank"))
                is_ins_target = any(k in ind_low for k in ("保险", "insurance"))

                candidates = [u for u in pool if u["stockCode"] != norm_sym]
                if is_fin_target:
                    if is_bank_target:
                        ordered = (
                            [u for u in candidates if u.get("sector") == "bank"]
                            + [u for u in candidates if u.get("sector") in ("financial", "insurance")]
                            + [u for u in candidates if u.get("sector") == "general"]
                        )
                    elif is_ins_target:
                        ordered = (
                            [u for u in candidates if u.get("sector") == "insurance"]
                            + [u for u in candidates if u.get("sector") in ("financial", "bank")]
                            + [u for u in candidates if u.get("sector") == "general"]
                        )
                    else:
                        ordered = (
                            [u for u in candidates if u.get("sector") in ("financial", "bank", "insurance")]
                            + [u for u in candidates if u.get("sector") == "general"]
                        )
                else:
                    if mkt == "US" and us_gics_sector:
                        same_gics = [u for u in candidates if u.get("gics_sector") == us_gics_sector]
                        other_gen = [u for u in candidates if u.get("gics_sector") != us_gics_sector and u.get("sector") == "general"]
                        rest = [u for u in candidates if u.get("gics_sector") != us_gics_sector and u.get("sector") != "general"]
                        ordered = same_gics + other_gen + rest
                    else:
                        ordered = (
                            [u for u in candidates if u.get("sector") == "general"]
                            + [u for u in candidates if u.get("sector") != "general"]
                        )

                for u in ordered[:8]:
                    entry: Dict[str, Any] = {"stockCode": u["stockCode"], "name": u["name"]}
                    if u.get("pe_ttm") is not None:
                        entry["pe_ttm"] = u["pe_ttm"]
                    if u.get("pb") is not None:
                        entry["pb"] = u["pb"]
                    if len(entry) > 2:
                        resolved_peers.append(entry)
            except Exception as exc:
                fetch_warnings.append(f"Auto-peers fetch failed: {exc}")

        latest_annual_dt = str(fs_rows[-1].get("report_date") or "")[:10] if fs_rows else ""
        latest_interim = self.fetch_latest_interim(norm_sym, market=mkt, latest_annual_date=latest_annual_dt, fx_mult=fx_mult)
        return {
            # Use "akshare" provider tag so unmodified data_builder._normalize_fs_row reads flat canonical fields
            "provider": "akshare",
            "symbol": norm_sym,
            "market": mkt,
            "currency": trading_currency,
            "report_currency": report_currency,
            "fx_rate": fx_mult,
            "profile": {
                "stockCode": norm_sym,
                "name": name,
                "total_shares": total_shares,
                "quote_pe_ttm": q.get("pe_ttm"),
                "quote_pb": q.get("pb"),
                "quote_market_cap": q.get("market_cap"),
                "trading_currency": trading_currency,
                "report_currency": report_currency,
                "fx_rate": fx_mult,
            },
            "industry_name": industry_name,
            "latest_candle": latest_candle,
            "fundamental_history": fund_hist,
            "fs_history": fs_rows,
            "latest_interim": latest_interim,
            "peers_raw": resolved_peers,
            "risk_free_rate": rf_rate,
            "fetch_meta": {
                "adapter": "eastmoney_global",
                "secid": secid,
                "fetch_mode": fetch_mode,
                "trading_currency": trading_currency,
                "report_currency": report_currency,
                "fx_rate": fx_mult,
                "warnings": fetch_warnings,
                "hist_points": len(fund_hist),
                "auto_peers_count": len(resolved_peers),
            },
        }
